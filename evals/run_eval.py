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

    # Give the fast tier's hidden reasoning 200 more tokens of room, in its own cache file so the
    # results stay comparable, then compare the two runs on the examples both have:
    python evals/run_eval.py --policies cascade --limit 50 --sleep 4 --reasoning-budget 200 \\
        --cache evals/results/cache-rb200.jsonl
    python evals/run_eval.py --compare evals/results/cache.jsonl evals/results/cache-rb200.jsonl

    # With that room, would "escalate when the cheap model thought for long" do better? Offline replay:
    python evals/run_eval.py --sweep-tokens --cache evals/results/cache-rb200.jsonl \\
        --fixed-from evals/results/cache.jsonl
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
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


def was_escalated(row: dict) -> bool:
    return len(cascade_steps(row.get("trace") or [])) > 1


def first_step_truncated(row: dict) -> bool:
    """Was the cascade's first answer cut off by max_tokens? Older rows only know the final answer's
    finish_reason, which is the first step's when the cascade didn't escalate."""
    trace = row.get("trace") or []
    if any(t.startswith("truncated:") for t in trace):
        return True
    return not was_escalated(row) and row.get("finish_reason") == "length"


_SKIP = re.compile(r"^([\w./-]+)(?: attempt \d+)?: (.+)$")


def fallback_reasons(row: dict) -> list[str]:
    """Why a model in the row's route was skipped or failed ("fast: groq near quota", ...), from the trace.
    Empty when every model asked for answered itself."""
    out = []
    for t in row.get("trace") or []:
        if m := _SKIP.match(t):
            out.append(f"{m.group(1)}: {m.group(2)[:80]}")
    return out


def cut_off_known(row: dict) -> bool:
    """Rows recorded before the gateway traced truncation can't say whether an escalated first answer
    was cut off."""
    trace = row.get("trace") or []
    return "max_tokens" in row or not was_escalated(row) or any(t.startswith("truncated:") for t in trace)


def summarize(rows: list[dict]) -> dict:
    n = len(rows)
    lats = [r["latency_ms"] for r in rows]
    return {
        "n": n,
        "accuracy": sum(r["correct"] for r in rows) / n,
        "escalated": sum(was_escalated(r) for r in rows) / n,
        "cut_off": (sum(first_step_truncated(r) for r in rows) / n) if all(map(cut_off_known, rows)) else None,
        "fallback": sum(bool(fallback_reasons(r)) for r in rows) / n,
        "cost_per_1k": statistics.fmean(r["cost"] for r in rows) * 1000,
        "p50": percentile(lats, 0.5),
        "p95": percentile(lats, 0.95),
    }


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% interval for a proportion k/n (Wilson score): honest at small n and near 0% or 100%."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0.0, centre - half), min(1.0, centre + half)


def mcnemar_p(up: int, down: int) -> float:
    """Exact two-sided McNemar test on the paired flips: how likely is a split this lopsided by chance
    if A and B were equally accurate? Only examples one got right and the other wrong carry information."""
    n = up + down
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(up, down) + 1)) / 2**n
    return min(1.0, 2 * tail)


def paired_bootstrap(a: list[bool], b: list[bool], reps: int = 4000, seed: int = 0) -> tuple[float, float]:
    """95% interval for accuracy(B) - accuracy(A), resampling examples with their pair intact."""
    rng, n = random.Random(seed), len(a)
    diffs = []
    for _ in range(reps):
        idx = [rng.randrange(n) for _ in range(n)]
        diffs.append(sum(b[i] - a[i] for i in idx) / n)
    diffs.sort()
    return diffs[int(0.025 * reps)], diffs[int(0.975 * reps) - 1]


def significance_line(a: list[bool], b: list[bool], up: int, down: int) -> str:
    lo, hi = paired_bootstrap(a, b)
    p = mcnemar_p(up, down)
    verdict = ("so the difference is unlikely to be chance" if p < 0.05 else
               "so this many examples can't tell them apart yet")
    return (f"Accuracy change {(sum(b) - sum(a)) / len(a) * 100:+.1f} pts, 95% CI {lo * 100:+.1f} to "
            f"{hi * 100:+.1f} pts (paired bootstrap); McNemar exact p = {p:.3f}, {verdict}.")


def compare(a: dict, b: dict, policies: list[str], names: tuple[str, str]) -> str:
    """Side by side, on the examples both cache files have for each policy, so the numbers are paired."""
    lines = []
    for policy in policies:
        ra = {i: r for (p, i), r in a.items() if p == policy and r.get("ok")}
        rb = {i: r for (p, i), r in b.items() if p == policy and r.get("ok")}
        ids = sorted(ra.keys() & rb.keys())
        if not ids:
            continue
        sa, sb = summarize([ra[i] for i in ids]), summarize([rb[i] for i in ids])
        flips_up = sum(not ra[i]["correct"] and rb[i]["correct"] for i in ids)
        flips_down = sum(ra[i]["correct"] and not rb[i]["correct"] for i in ids)
        lines += [
            f"### {policy}: {len(ids)} examples in both",
            "",
            f"| Metric | A: {names[0]} | B: {names[1]} | Change |",
            "|---|---|---|---|",
            "| Accuracy " + _pts(sa, sb, "accuracy", ".1%"),
            "| Escalated to the next step " + _pts(sa, sb, "escalated"),
            "| First answer cut off by max_tokens " + _pts(sa, sb, "cut_off"),
            "| A model was skipped or failed (fallback) " + _pts(sa, sb, "fallback"),
            "| Shadow cost / 1k req " + _rel(sa, sb, "cost_per_1k", ".4f", pre="$"),
            "| p50 latency " + _rel(sa, sb, "p50", ".0f", post=" ms"),
            "| p95 latency " + _rel(sa, sb, "p95", ".0f", post=" ms"),
            "",
            f"B got {flips_up} examples right that A got wrong, and {flips_down} wrong that A got right.",
            significance_line([ra[i]["correct"] for i in ids], [rb[i]["correct"] for i in ids], flips_up, flips_down),
            "",
        ]
    return "\n".join(lines).rstrip() if lines else "No policy has examples in both files."


def _pts(sa: dict, sb: dict, k: str, fmt: str = ".0%") -> str:
    if sa[k] is None or sb[k] is None:
        show = ["n/a (older rows)" if v is None else f"{v:{fmt}}" for v in (sa[k], sb[k])]
        return f"| {show[0]} | {show[1]} | - |"
    return f"| {sa[k]:{fmt}} | {sb[k]:{fmt}} | {(sb[k] - sa[k]) * 100:+.1f} pts |"


def _rel(sa: dict, sb: dict, k: str, fmt: str, pre: str = "", post: str = "") -> str:
    return f"| {pre}{sa[k]:{fmt}}{post} | {pre}{sb[k]:{fmt}}{post} | {_pct_change(sa[k], sb[k])} |"


def _pct_change(a: float, b: float) -> str:
    return f"{(b - a) / a:+.0%}" if a else "n/a"


def check_settings(cache: dict, budget: int | None, max_tokens: int) -> str | None:
    """Rows in one cache file must come from one setup, or the table mixes two experiments. Rows from
    before these fields existed were recorded with no reasoning budget."""
    want = budget or 0
    for row in cache.values():
        have = row.get("reasoning_budget", 0) or 0
        if have != want:
            return (f"this cache file has rows recorded with --reasoning-budget {have}, not {want}; "
                    "give this run its own file with --cache evals/results/cache-<name>.jsonl")
        if "max_tokens" in row and row["max_tokens"] != max_tokens:
            return (f"this cache file has rows recorded with --max-tokens {row['max_tokens']}, not {max_tokens}; "
                    "give this run its own file with --cache")
    return None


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


def sweep_tokens(cache: dict, fixed_rows: dict, thresholds: list[int]) -> str:
    """Replay cascade.escalate_above_tokens offline: escalate when the first step's answer used more than N
    output tokens (thinking included). Needs cascade rows recorded with this version (they carry
    completion_tokens), ideally from a run with a reasoning budget so few answers were cut off. An example
    that escalates takes the strong model's answer and cost from the fixed policy's row (fixed_rows), on
    top of what the first step cost.
    """
    fixed = {i: r for (p, i), r in fixed_rows.items() if p == "fixed" and r.get("ok")}
    rows = [r for (p, _), r in cache.items() if p == "cascade" and r.get("ok") and r.get("trace")]
    tokens = sorted(r["completion_tokens"] for r in rows
                    if not was_escalated(r) and isinstance(r.get("completion_tokens"), int))
    if not tokens:
        return "No cascade rows with token counts yet. Run the cascade with this version first."
    lines = [
        (f"Replay of escalate_above_tokens over {len(rows)} cascade examples. First-step answers that finished "
        f"used {percentile(tokens, .5):.0f} output tokens (median), {percentile(tokens, .9):.0f} (p90), "
        f"{tokens[-1]} (max)."),
        "",
        "| Escalate above | Accuracy | Escalated | Shadow cost / 1k req | Missing strong answers |",
        "|---|---|---|---|---|",
    ]
    for t in [None, *thresholds]:
        correct = cost = escalations = missing = n = 0
        for r in rows:
            first_tokens = r.get("completion_tokens")
            if was_escalated(r):
                escalations += 1
                correct += r["correct"]
                cost += r["cost"]
            elif t is not None and isinstance(first_tokens, int) and first_tokens > t:
                escalations += 1
                if r["id"] not in fixed:
                    missing += 1
                    continue
                correct += fixed[r["id"]]["correct"]
                cost += r["cost"] + fixed[r["id"]]["cost"]
            else:
                correct += r["correct"]
                cost += r["cost"]
            n += 1
        if n:
            label = "off" if t is None else str(t)
            lines.append(f"| {label} | {correct / n:.1%} | {escalations / len(rows):.0%} | "
                         f"${cost / n * 1000:.4f} | {missing} |")
    return "\n".join(lines)


def replay_escalate(cache: dict, fixed_rows: dict, models: list[str]) -> str:
    """Replay "escalate when the cheap step was served by one of `models`" (cascade.trust_weaker_fallback
    off) on recorded cascade rows, offline. Such a row takes the strong model's answer and cost from the
    fixed policy's row, on top of what it already cost."""
    fixed = {i: r for (p, i), r in fixed_rows.items() if p == "fixed" and r.get("ok")}
    rows = [r for (p, _), r in cache.items() if p == "cascade" and r.get("ok")]
    if not rows:
        return "No cascade rows in this cache file."
    by_model: dict[str, list[bool]] = {}
    for r in rows:
        by_model.setdefault(r["served_model"], []).append(r["correct"])
    lines = [
        "Accuracy by the model that answered, as recorded:",
        "",
        "| Served by | n | Accuracy |",
        "|---|---|---|",
        *(f"| {m} | {len(v)} | {sum(v) / len(v):.1%} |" for m, v in sorted(by_model.items(), key=lambda x: -len(x[1]))),
        "",
    ]
    kept, after_rows, missing = [], [], 0
    for r in rows:
        if r["served_model"] in models and not was_escalated(r):
            f = fixed.get(r["id"])
            if f is None:
                missing += 1  # left out of both columns, so they stay paired
                continue
            kept.append(r)
            esc_trace = [*(r.get("trace") or []), "cascade:replayed:confidence=0.00", "cascade:strong:confidence=1.00"]
            after_rows.append({**r, "correct": f["correct"], "cost": r["cost"] + f["cost"], "trace": esc_trace,
                               "latency_ms": r["latency_ms"] + f["latency_ms"]})
        else:
            kept.append(r)
            after_rows.append(r)
    before, after = summarize(kept), summarize(after_rows)
    lines += [
        f"Replay: escalate answers served by {', '.join(models)} (strong answers from the fixed rows):",
        "",
        "| Metric | As recorded | Escalating them | Change |",
        "|---|---|---|---|",
        "| Accuracy " + _pts(before, after, "accuracy", ".1%"),
        "| Escalated to the next step " + _pts(before, after, "escalated"),
        "| Shadow cost / 1k req " + _rel(before, after, "cost_per_1k", ".4f", pre="$"),
        "| p95 latency " + _rel(before, after, "p95", ".0f", post=" ms"),
    ]
    if missing:
        lines += ["", (f"{missing} examples had no fixed row to take the strong answer from and were left out of "
                       "both columns. Run the fixed policy on those examples to include them.")]
    return "\n".join(lines)


def report(cache: dict, policies: list[str]) -> str:
    lines = [
        "| Policy | n | Accuracy | 95% CI | Shadow cost / 1k req | p50 latency | p95 latency | Escalated | Models used |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for policy in policies:
        rows = [r for (p, _), r in cache.items() if p == policy and r.get("ok")]
        if not rows:
            continue
        right = sum(r["correct"] for r in rows)
        acc = right / len(rows)
        lo, hi = wilson(right, len(rows))
        cost = statistics.fmean(r["cost"] for r in rows) * 1000
        lats = [r["latency_ms"] for r in rows]
        models: dict[str, int] = {}
        for r in rows:
            models[r["served_model"]] = models.get(r["served_model"], 0) + 1
        mix = ", ".join(f"{m} {c * 100 // len(rows)}%" for m, c in sorted(models.items(), key=lambda x: -x[1]))
        esc = f"{sum(was_escalated(r) for r in rows) / len(rows):.0%}" if policy == "cascade" else "-"
        lines.append(
            f"| {policy} | {len(rows)} | {acc:.1%} | {lo:.0%}-{hi:.0%} | ${cost:.4f} | {percentile(lats, .5):.0f} ms | "
            f"{percentile(lats, .95):.0f} ms | {esc} | {mix} |"
        )
    notes = []
    for policy in policies:
        rows = [r for (p, _), r in cache.items() if p == policy and r.get("ok") and "finish_reason" in r]
        cut = sum(r["finish_reason"] == "length" for r in rows)
        if cut:
            notes.append(f"- {policy}: {cut} of {len(rows)} final answers were cut off by max_tokens")
        if policy == "cascade":
            first = sum(first_step_truncated(r) for r in rows)
            if first:
                notes.append(f"- cascade: the first step's answer was cut off on {first} of {len(rows)} examples")
        fell = [r for r in rows if fallback_reasons(r)]
        if fell:
            reasons: dict[str, int] = {}
            for r in fell:
                for reason in dict.fromkeys(fallback_reasons(r)):
                    reasons[reason] = reasons.get(reason, 0) + 1
            top = sorted(reasons.items(), key=lambda x: -x[1])[:3]
            notes.append(f"- {policy}: on {len(fell)} of {len(rows)} examples a model was skipped or failed. "
                         "Most common: " + "; ".join(f"{why} ({c}x)" for why, c in top))
        rt = [r["reasoning_tokens"] for r in rows if isinstance(r.get("reasoning_tokens"), int)]
        if rt:
            notes.append(f"- {policy}: final answers used {statistics.median(rt):.0f} reasoning tokens (median), "
                         f"{percentile(rt, .95):.0f} (p95)")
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
    ap.add_argument("--redo-fallbacks", nargs="*", default=[], metavar="POLICY",
                    help="re-send cached examples of these policies on which a model was skipped or failed "
                         "(e.g. Groq out of quota), so a quota-starved run can be repaired; the new row replaces "
                         "the old one")
    ap.add_argument("--stop-on-quota", type=int, default=3, metavar="N",
                    help="stop a policy after N rows in a row fall back because a provider is out of quota "
                         "(0 = never), so a quota-starved run doesn't record hundreds of skewed rows")
    ap.add_argument("--max-tokens", type=int, default=40)
    ap.add_argument("--low-priority", action="store_true",
                    help="send x-priority: low, so the run leaves each provider's reserved quota (QUOTA_RESERVE) free")
    ap.add_argument("--reasoning-budget", type=int, default=None, metavar="N",
                    help="extra max_tokens room for reasoning models' hidden thinking (x-reasoning-budget); "
                         "default: what the gateway's config says. Use its own --cache file.")
    ap.add_argument("--sweep-tokens", action="store_true",
                    help="replay cascade.escalate_above_tokens at several N (offline, no requests)")
    ap.add_argument("--replay-escalate", nargs="+", default=None, metavar="MODEL",
                    help="replay escalating cascade answers served by these models, e.g. local-small (offline)")
    ap.add_argument("--fixed-from", default=None, metavar="CACHE.jsonl",
                    help="for --sweep-tokens: take the strong model's answers from this file's fixed rows "
                         "(default: the --cache file). The budget doesn't change the strong model's answers.")
    ap.add_argument("--compare", nargs=2, metavar=("A.jsonl", "B.jsonl"),
                    help="compare two cache files on the examples both have (offline, no requests)")
    args = ap.parse_args()

    if args.compare:
        a, b = (load_cache(Path(f)) for f in args.compare)
        pa, pb = (Path(f) for f in args.compare)
        names = (pa.stem, pb.stem) if pa.stem != pb.stem else (f"{pa.parent.name}/{pa.stem}", f"{pb.parent.name}/{pb.stem}")
        print(compare(a, b, args.policies, names))
        return

    cache_path = Path(args.cache)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache = load_cache(cache_path)

    if args.sweep:
        print(sweep(cache, [round(0.5 + 0.05 * i, 2) for i in range(11)]))
        return

    if args.replay_escalate:
        fixed_rows = load_cache(Path(args.fixed_from)) if args.fixed_from else cache
        print(replay_escalate(cache, fixed_rows, args.replay_escalate))
        return

    if args.sweep_tokens:
        fixed_rows = load_cache(Path(args.fixed_from)) if args.fixed_from else cache
        print(sweep_tokens(cache, fixed_rows, [20, 25, 30, 35, 40, 50, 60, 80, 100, 150]))
        return

    if not args.report_only:
        if problem := check_settings(cache, args.reasoning_budget, args.max_tokens):
            sys.exit(f"error: {problem}")
        examples = [json.loads(line) for line in Path(args.data).read_text().splitlines()]
        auth = {"authorization": f"Bearer {args.api_key}"} if args.api_key else {}
        if args.reasoning_budget is not None:
            auth["x-reasoning-budget"] = str(args.reasoning_budget)
        with httpx.Client(timeout=120, headers=auth) as client, cache_path.open("a") as out:
            for policy in args.policies:
                sent = 0
                quota_streak = 0  # rows in a row where a model was skipped for quota or rate limit
                for ex in examples:
                    cached = cache.get((policy, ex["id"]))
                    redo = policy in args.redo_fallbacks and bool(fallback_reasons(cached or {}))
                    if cached and not redo and not (policy in args.refresh and "trace" not in cached):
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
                                 "x-cache": "bypass", **({"x-priority": "low"} if args.low_priority else {})},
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
                        "max_tokens": args.max_tokens, "reasoning_budget": args.reasoning_budget or 0,
                        "completion_tokens": (data.get("usage") or {}).get("completion_tokens"),
                        "reasoning_tokens": ((data.get("usage") or {}).get("completion_tokens_details") or {})
                        .get("reasoning_tokens"),
                    }
                    cache[(policy, ex["id"])] = row
                    out.write(json.dumps(row) + "\n")
                    starved = [w for w in fallback_reasons(row) if "near quota" in w or "Rate limit" in w
                               or "rate limited" in w]
                    quota_streak = quota_streak + 1 if starved else 0
                    if args.stop_on_quota and quota_streak >= args.stop_on_quota:
                        print(f"[{policy}] stopping: {quota_streak} rows in a row fell back because a provider is "
                              f"out of quota ({starved[0]}). Rerun later with --redo-fallbacks {policy}.",
                              file=sys.stderr)
                        out.flush()
                        break
                    out.flush()
                    if args.sleep:
                        time.sleep(args.sleep)
                print(f"[{policy}] sent {sent} new requests")

    table = report(cache, args.policies)
    print("\n" + table)
    (cache_path.parent / "results.md").write_text(table + "\n")


if __name__ == "__main__":
    main()
