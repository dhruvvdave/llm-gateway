"""Do several gateway processes enforce one limit, or one limit each? Counts what got through.

Start the mock and a gateway with loadtest/shared_state.yaml and GATEWAY_WORKERS=2, once with REDIS_URL
and once without, then run one scenario against each:

    python loadtest/shared_state.py ratelimit --key <key>   # per-key limit (gateway at 60/min)
    python loadtest/shared_state.py quota                   # provider rpm 60, overflow falls back
    python loadtest/shared_state.py breaker                 # flaky provider always fails

Each opens a new connection per request (no keep-alive), so the OS spreads requests over the gateway's
worker processes the way a load balancer spreads them over replicas. Mock provider only: never real ones.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import time
from collections import Counter

import httpx

MODELS = {"ratelimit": "auto", "quota": "limited-small", "breaker": "flaky-small"}


def metric_sum(text: str, name: str, **labels: str) -> float:
    total = 0.0
    for line in text.splitlines():
        if not line.startswith(name + "{") and not line.startswith(name + " "):
            continue
        if all(f'{k}="{v}"' in line for k, v in labels.items()):
            total += float(line.rsplit(" ", 1)[1])
    return total


async def run(args) -> dict:
    headers = {"x-run-tag": f"shared-{args.scenario}"}
    if args.key:
        headers["authorization"] = f"Bearer {args.key}"
    limits = httpx.Limits(max_keepalive_connections=0)  # a fresh connection each time: spread over workers
    statuses: Counter = Counter()
    providers: Counter = Counter()
    latencies: list[float] = []
    async with httpx.AsyncClient(base_url=args.host, timeout=30, limits=limits) as client:
        async def get(path: str, **kw) -> httpx.Response:
            for attempt in range(5):
                try:
                    return await client.get(path, **kw)
                except httpx.TransportError:
                    await asyncio.sleep(0.5 * (attempt + 1))
            return await client.get(path, **kw)

        before = (await get("/metrics")).text
        deadline = time.monotonic() + args.duration

        async def worker():
            while time.monotonic() < deadline:
                body = {"model": MODELS[args.scenario], "max_tokens": 20, "temperature": 0.2,
                        "messages": [{"role": "user", "content": f"hello #{random.random():.8f}"}]}
                t0 = time.perf_counter()
                try:
                    r = await client.post("/v1/chat/completions", json=body, headers=headers)
                except httpx.TransportError as e:  # count it and go on; a dropped connection isn't a verdict
                    statuses[type(e).__name__] += 1
                    await asyncio.sleep(0.1)
                    continue
                latencies.append((time.perf_counter() - t0) * 1000)
                statuses[r.status_code] += 1
                if r.status_code == 200:
                    providers[r.json()["x_gateway"]["provider"]] += 1
                if args.pause:
                    await asyncio.sleep(args.pause)

        started = time.monotonic()
        await asyncio.gather(*[worker() for _ in range(args.concurrency)])
        elapsed = time.monotonic() - started
        after = (await get("/metrics")).text
        state = (await get("/admin/status", headers=headers)).json().get("state")

    errors = {p: metric_sum(after, "gateway_upstream_errors_total", provider=p)
              - metric_sum(before, "gateway_upstream_errors_total", provider=p) for p in ("limited", "flaky", "spare")}
    q = statistics.quantiles(latencies, n=100) if len(latencies) > 1 else [0] * 99
    return {
        "scenario": args.scenario, "state": state, "seconds": round(elapsed, 1), "requests": sum(statuses.values()),
        "status": dict(statuses), "served_by": dict(providers),
        "per_minute": {f"status_{k}": round(v * 60 / elapsed, 1) for k, v in statuses.items()}
        | {f"served_by_{k}": round(v * 60 / elapsed, 1) for k, v in providers.items()},
        "upstream_errors": {k: int(v) for k, v in errors.items() if v},
        "latency_ms": {"p50": round(q[49], 1), "p95": round(q[94], 1), "p99": round(q[98], 1)},
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("scenario", choices=sorted(MODELS))
    p.add_argument("--host", default="http://localhost:8001")
    p.add_argument("--key", help="gateway access key (needed for the ratelimit scenario)")
    p.add_argument("--duration", type=float, default=60, help="seconds; use 60+ so per-minute numbers mean something")
    p.add_argument("--concurrency", type=int, default=8)
    p.add_argument("--pause", type=float, default=0.05,
                   help="seconds each client waits between requests, so refused requests don't flood the host with "
                        "short-lived connections")
    args = p.parse_args()
    out = asyncio.run(run(args))
    print(json.dumps(out, indent=2))
    if args.scenario == "ratelimit":
        print(f"\nlet through: {out['per_minute'].get('status_200', 0)}/min", end="  ")
    elif args.scenario == "quota":
        print(f"\nsent to the 60 rpm provider: {out['per_minute'].get('served_by_limited', 0)}/min", end="  ")
    else:
        print(f"\nfailed calls to the broken provider: {out['upstream_errors'].get('flaky', 0)}", end="  ")
    print(f"(state: {(out['state'] or {}).get('backend')})")


if __name__ == "__main__":
    main()
