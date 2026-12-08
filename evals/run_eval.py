"""Score routing policies on the transaction-classification eval, through the gateway.

For each policy it records accuracy, shadow cost, latency and which model answered. Results are
cached per (policy, example) in evals/results/cache.jsonl, so a run interrupted by a daily cap
picks up where it stopped and never spends quota twice on the same example.

    # Against real free tiers, in small batches (respect the daily caps):
    python evals/run_eval.py --policies fixed rules cascade --limit 50 --sleep 2.5

    # Dry run against the mock provider (gateway started with config/mock.yaml):
    python evals/run_eval.py --mock --policies fixed rules cascade

    # Print the results table from the cache without sending anything:
    python evals/run_eval.py --report-only

    # How would the cascade do at other confidence thresholds? Replays cached cascade and fixed
    # results offline, no requests. Needs rows recorded by this version (they carry the confidence).
    python evals/run_eval.py --sweep
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from generate_dataset import CATEGORIES

SYSTEM = (
    "You categorize bank transactions. Categories: " + ", ".join(CATEGORIES) + ". "
    'Reply with JSON only: {"category": "<one category>", "confidence": <0..1>}.'
)


def load_cache(path: Path) -> dict[tuple[str, str], dict]:
    out = {}
    if path.exists():
        for line in path.read_text().splitlines():
            row = json.loads(line)
            out[(row["policy"], row["id"])] = row
    return out


def parse_category(content: str) -> str | None:
    m = re.search(r"\{.*\}", content or "", re.DOTALL)
    if m:
        try:
            cat = str(json.loads(m.group(0)).get("category", "")).strip().lower()
            return cat if cat in CATEGORIES else None
        except json.JSONDecodeError:
            pass
    words = re.findall(r"[a-z]+", (content or "").lower())
    return next((w for w in words if w in CATEGORIES), None)


def percentile(values: list[float], p: float) -> float:
    if not values:
        return float("nan")
    values = sorted(values)
    k = (len(values) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


_CONF = re.compile(r"^cascade:([^:]+):confidence=([0-9.]+)$")


def cascade_steps(trace: list[str]) -> list[tuple[str, float]]:
    """[(model, confidence), ...] for each cascade step, from the gateway's trace."""
    return [(m.group(1), float(m.group(2))) for t in trace if (m := _CONF.match(t))]


def sweep(cache: dict, thresholds: list[float]) -> str:
    """Replay the cascade at other thresholds from cached results.

    For each example: if the first step's confidence clears the threshold, the cascade keeps the first
    step's answer (known when the cascade didn't escalate); otherwise it escalates and gets the strong
    model's answer (from the cascade row if it escalated, else from the fixed policy's row, which always
    uses the strong model). Thresholds below the one the rows were recorded at would need first-step
    answers that escalated rows don't have, so they're skipped.
    """
    fixed = {i: r for (p, i), r in cache.items() if p == "fixed" and r.get("ok")}
    rows = [r for (p, _), r in cache.items() if p == "cascade" and r.get("ok") and r.get("trace")]
    usable = []
    recorded_at = 0.0
    for r in rows:
        steps = cascade_steps(r["trace"])
        if not steps:
            continue
        escalated = len(steps) > 1
        if escalated:
            recorded_at = max(recorded_at, steps[0][1] + 1e-9)
        usable.append((r, steps, escalated))
    if not usable:
        return "No cascade rows with confidences yet. Run the cascade policy with this version first."
    lines = [
        f"Cascade replay over {len(usable)} examples (first-step model {usable[0][1][0][0]}).",
        "",
        "| Threshold | Accuracy | Escalated | Shadow cost / 1k req | Missing strong answers |",
        "|---|---|---|---|---|",
    ]
    for t in thresholds:
        if t < recorded_at:
            continue
        correct = cost = escalations = missing = n = 0
        for r, steps, escalated in usable:
            first_conf = steps[0][1]
            if first_conf >= t and not escalated:
                correct += r["correct"]
                cost += r["cost"]
            else:
                escalations += 1
                if escalated:
                    correct += r["correct"]
                    cost += r["cost"]
                elif r["id"] in fixed:
                    # Paid for the first step, then the strong model's answer.
                    correct += fixed[r["id"]]["correct"]
                    cost += r["cost"] + fixed[r["id"]]["cost"]
                else:
                    missing += 1
                    continue
            n += 1
        if n:
            lines.append(f"| {t:.2f} | {correct / n:.1%} | {escalations / len(usable):.0%} | "
                         f"${cost / n * 1000:.4f} | {missing} |")
    return "\n".join(lines)


def report(cache: dict, policies: list[str]) -> str:
    lines = [
        "| Policy | n | Accuracy | Shadow cost / 1k req | p50 latency | p95 latency | Models used |",
        "|---|---|---|---|---|---|---|",
    ]
    for policy in policies:
        rows = [r for (p, _), r in cache.items() if p == policy and r.get("ok")]
        if not rows:
            continue
        acc = sum(r["correct"] for r in rows) / len(rows)
        cost = statistics.fmean(r["cost"] for r in rows) * 1000
        lats = [r["latency_ms"] for r in rows]
        models: dict[str, int] = {}
        for r in rows:
            models[r["served_model"]] = models.get(r["served_model"], 0) + 1
        mix = ", ".join(f"{m} {c * 100 // len(rows)}%" for m, c in sorted(models.items(), key=lambda x: -x[1]))
        lines.append(
            f"| {policy} | {len(rows)} | {acc:.1%} | ${cost:.4f} | {percentile(lats, .5):.0f} ms | "
            f"{percentile(lats, .95):.0f} ms | {mix} |"
        )
    notes = []
    for policy in policies:
        rows = [r for (p, _), r in cache.items() if p == policy and r.get("ok") and "finish_reason" in r]
        cut = sum(r["finish_reason"] == "length" for r in rows)
        if cut:
            notes.append(f"- {policy}: {cut} of {len(rows)} answers were cut off by max_tokens")
    if notes:
        lines += ["", *notes]
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gateway", default="http://localhost:8000")
    ap.add_argument("--data", default="evals/data/transactions.jsonl")
    ap.add_argument("--policies", nargs="+", default=["fixed", "rules", "cascade"])
    ap.add_argument("--limit", type=int, default=None, help="max NEW examples per policy this run")
    ap.add_argument("--sleep", type=float, default=0.0, help="seconds between requests (stay under RPM caps)")
    ap.add_argument("--mock", action="store_true", help="add a hidden label hint the mock provider understands")
    ap.add_argument("--cache", default="evals/results/cache.jsonl")
    ap.add_argument("--api-key", default=os.environ.get("GATEWAY_API_KEY"),
                    help="gateway API key, if it has auth on (default: $GATEWAY_API_KEY)")
    ap.add_argument("--report-only", action="store_true")
    ap.add_argument("--sweep", action="store_true", help="replay the cascade at other thresholds (offline)")
    ap.add_argument("--refresh", nargs="*", default=[], metavar="POLICY",
                    help="re-send examples already cached for these policies (e.g. to record confidences)")
    ap.add_argument("--max-tokens", type=int, default=40)
    args = ap.parse_args()

    cache_path = Path(args.cache)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache = load_cache(cache_path)

    if args.sweep:
        print(sweep(cache, [round(0.5 + 0.05 * i, 2) for i in range(11)]))
        return

    if not args.report_only:
        examples = [json.loads(line) for line in Path(args.data).read_text().splitlines()]
        auth = {"authorization": f"Bearer {args.api_key}"} if args.api_key else {}
        with httpx.Client(timeout=120, headers=auth) as client, cache_path.open("a") as out:
            for policy in args.policies:
                sent = 0
                for ex in examples:
                    cached = cache.get((policy, ex["id"]))
                    if cached and not (policy in args.refresh and "trace" not in cached):
                        continue
                    if args.limit is not None and sent >= args.limit:
                        break
                    user = ex["text"] + (f" [[expected:{ex['label']}]]" if args.mock else "")
                    t0 = time.perf_counter()
                    resp = client.post(
                        f"{args.gateway}/v1/chat/completions",
                        json={
                            "model": "auto", "temperature": 0, "max_tokens": args.max_tokens,
                            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
                        },
                        headers={"x-routing-policy": policy, "x-task": "classify", "x-run-tag": f"eval-{policy}",
                                 "x-cache": "bypass"},
                    )
                    sent += 1
                    if resp.status_code != 200:
                        print(f"[{policy}] {ex['id']}: HTTP {resp.status_code} {resp.text[:200]}", file=sys.stderr)
                        if resp.status_code == 503:
                            print("every route failed (daily caps?); stopping this policy", file=sys.stderr)
                            break
                        continue
                    data = resp.json()
                    gw = data["x_gateway"]
                    choice = data["choices"][0]
                    predicted = parse_category(choice["message"]["content"])
                    row = {
                        "policy": policy, "id": ex["id"], "ok": True, "label": ex["label"], "predicted": predicted,
                        "correct": predicted == ex["label"], "served_model": gw["served_model"],
                        "cost": gw["shadow_cost_usd"],
                        # Cache hits inside the gateway would understate latency; use client wall time.
                        "latency_ms": (time.perf_counter() - t0) * 1000, "cache_hit": gw["cache_hit"],
                        "finish_reason": choice.get("finish_reason"), "trace": gw.get("trace", []),
                    }
                    cache[(policy, ex["id"])] = row
                    out.write(json.dumps(row) + "\n")
                    out.flush()
                    if args.sleep:
                        time.sleep(args.sleep)
                print(f"[{policy}] sent {sent} new requests")

    table = report(cache, args.policies)
    print("\n" + table)
    (cache_path.parent / "results.md").write_text(table + "\n")


if __name__ == "__main__":
    main()
