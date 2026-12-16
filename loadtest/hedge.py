"""What does hedging buy? Tail latency against extra upstream calls, in-process against the real mock.

The mock provider (mock_provider/app.py) runs in this process through httpx's ASGI transport, with its usual
log-normal latency (median 300 ms, sigma 0.5: a long right tail like real providers). Requests go through
the router to mock-small with hedging off, then hedged after a few delays. Rounds alternate to cancel drift.

    python loadtest/hedge.py                       # 2000 requests per setting, 50 at a time
    python loadtest/hedge.py --after 400 600 800 -n 4000
    python loadtest/hedge.py --stall-rate 0.02     # 2% of calls stall 3 s, as free tiers sometimes do

The mock's latencies are independent per request, which is the best case for hedging. A real provider
that is slow is often slow for everyone for a while, so there a hedge to a *different* provider
(`hedge.to`) is what helps.
"""

from __future__ import annotations

import argparse
import asyncio
import statistics
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gateway.config import load_settings
from gateway.providers import ProviderClient
from gateway.router import Router
from gateway.state import LocalState
from mock_provider import app as mock


class Counting(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport):
        self.inner, self.calls = inner, 0

    async def handle_async_request(self, request):
        self.calls += 1
        return await self.inner.handle_async_request(request)


async def run(after_ms: float | None, n: int, concurrency: int, model: str) -> dict:
    settings = load_settings(ROOT / "config/mock.yaml")
    settings.cache["enabled"] = False
    m = settings.models[model]
    m.hedge_after_ms, m.hedge_to = after_ms, None
    transport = Counting(httpx.ASGITransport(app=mock.app))
    client = httpx.AsyncClient(transport=transport, base_url="http://mock:9000")
    router = Router(settings, ProviderClient(client), state=LocalState())
    sem = asyncio.Semaphore(concurrency)
    latencies: list[float] = []
    hedged = 0

    async def one(i: int) -> None:
        nonlocal hedged
        async with sem:
            res = await router.route({"model": model, "messages": [{"role": "user", "content": f"hi {i}"}]},
                                     use_cache=False)
            latencies.append(res.latency_ms)
            hedged += any(t.startswith("hedge:") for t in res.trace)

    await asyncio.gather(*(one(i) for i in range(n)))
    await client.aclose()
    q = statistics.quantiles(latencies, n=100)
    return {"p50": q[49], "p95": q[94], "p99": q[98], "extra_calls": transport.calls / n - 1, "hedged": hedged / n}


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-n", type=int, default=2000)
    p.add_argument("--concurrency", type=int, default=50)
    p.add_argument("--after", type=float, nargs="+", default=[500, 650, 800], help="hedge delays in ms")
    p.add_argument("--rounds", type=int, default=3)
    p.add_argument("--model", default="mock-small")
    p.add_argument("--stall-rate", type=float, default=0.0, help="fraction of mock calls that stall")
    p.add_argument("--stall-ms", type=float, default=3000)
    args = p.parse_args()
    mock.CONFIG.update(latency_ms=300, latency_sigma=0.5, error_rate=0, rate_limit_rps=0,
                       stall_rate=args.stall_rate, stall_ms=args.stall_ms)
    settings = [None, *args.after]
    results: dict = {s: [] for s in settings}
    for _ in range(args.rounds):
        for s in settings:
            results[s].append(await run(s, args.n, args.concurrency, args.model))
    print("| Hedge after | p50 | p95 | p99 | Requests hedged | Extra upstream calls |")
    print("|---|---|---|---|---|---|")
    for s in settings:
        med = {k: statistics.median(r[k] for r in results[s]) for k in results[s][0]}
        label = "off" if s is None else f"{s:.0f} ms"
        print(f"| {label} | {med['p50']:.0f} ms | {med['p95']:.0f} ms | {med['p99']:.0f} ms | "
              f"{med['hedged']:.1%} | {med['extra_calls']:.1%} |")


if __name__ == "__main__":
    asyncio.run(main())
