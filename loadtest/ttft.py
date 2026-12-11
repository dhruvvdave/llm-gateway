"""Time to first token, streamed vs not, through the gateway.

Without streaming the client sees nothing until the whole answer is done, so its "first token" time is the
full latency. With streaming it is the time until the first content chunk arrives.

    python loadtest/ttft.py --gateway http://localhost:8001 --model mock-small -n 100

Run it against the mock (or a handful of requests against a real model); it sends 2n requests.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import time

import httpx


def pct(values: list[float], p: float) -> float:
    values = sorted(values)
    k = (len(values) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def run(client: httpx.Client, url: str, body: dict, stream: bool) -> tuple[float, float]:
    """(seconds to first content, seconds to the end)."""
    t0 = time.perf_counter()
    if not stream:
        client.post(url, json=body).raise_for_status()
        total = time.perf_counter() - t0
        return total, total
    first = None
    with client.stream("POST", url, json={**body, "stream": True}) as r:
        r.raise_for_status()
        for line in r.iter_lines():
            if first is None and line.startswith("data: {"):
                chunk = json.loads(line[6:])
                if any((c.get("delta") or {}).get("content") for c in chunk.get("choices") or []):
                    first = time.perf_counter() - t0
    total = time.perf_counter() - t0
    return (first if first is not None else total), total


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--gateway", default="http://localhost:8001")
    ap.add_argument("--model", default="mock-small")
    ap.add_argument("-n", type=int, default=100)
    args = ap.parse_args()
    headers = {"x-run-tag": "ttft", "x-cache": "bypass"}
    if key := os.environ.get("GATEWAY_API_KEY"):
        headers["authorization"] = f"Bearer {key}"
    body = {"model": args.model, "messages": [{"role": "user", "content": "Explain what a gateway does in two sentences."}]}
    url = f"{args.gateway}/v1/chat/completions"
    print("| Mode | n | First token p50 | First token p95 | Full reply p50 |")
    print("|---|---|---|---|---|")
    with httpx.Client(timeout=120, headers=headers) as client:
        for stream in (False, True):
            runs = [run(client, url, body, stream) for _ in range(args.n)]
            firsts = [f * 1000 for f, _ in runs]
            totals = [t * 1000 for _, t in runs]
            print(f"| {'stream' if stream else 'no stream'} | {args.n} | {statistics.median(firsts):.0f} ms | "
                  f"{pct(firsts, 0.95):.0f} ms | {statistics.median(totals):.0f} ms |")


if __name__ == "__main__":
    main()
