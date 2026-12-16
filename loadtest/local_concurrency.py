"""What happens when more requests go to the local model than it can generate at once? In-process.

Ollama on a laptop generates OLLAMA_NUM_PARALLEL answers at a time (here 2, about 1.5 s each) and queues
the rest, so each queued request waits for every answer ahead of it. Traffic for `local-small` arrives at
2 requests/s for 2 minutes, more than the 1.33/s it can serve. Before: no limit, everything queues in
Ollama. After: limits.concurrency 2 with queue_ms 500, so the overflow goes to `fast` on Groq (0.4 s).

Time runs 10x faster than real (all delays divided by 10) and is reported back in real seconds.

    python loadtest/local_concurrency.py
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gateway.config import load_settings
from gateway.providers import ProviderClient
from gateway.router import NoRouteError, Router
from gateway.state import LocalState

SCALE = 10  # simulated seconds per real second


async def run(limit: int | None, rate: float, seconds: float, seed: int) -> dict:
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        os.environ.setdefault(var, "sim")
    os.environ["OLLAMA_BASE_URL"] = "http://ollama.local/v1"
    s = load_settings(ROOT / "config/providers.yaml")
    s.cache["enabled"] = False
    s.reliability["deadline_s"] = 30 / SCALE
    for p in s.providers.values():
        p.limits = {}
        p.timeout_s /= SCALE
    s.providers["ollama"].concurrency = limit
    s.providers["ollama"].queue_ms = 500 / SCALE
    rng = random.Random(seed)  # service times
    arrivals = random.Random(seed + 1)  # same arrivals in both runs
    ollama = asyncio.Semaphore(2)  # Ollama's own parallelism; the rest wait inside Ollama

    async def upstream(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.host == "ollama.local":
            async with ollama:
                await asyncio.sleep(rng.uniform(1.0, 2.0) / SCALE)
        else:
            await asyncio.sleep(rng.uniform(0.25, 0.6) / SCALE)
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": body["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 60, "completion_tokens": 150, "total_tokens": 210}})

    r = Router(s, ProviderClient(httpx.AsyncClient(transport=httpx.MockTransport(upstream))), state=LocalState())
    latencies, served, failed, cost = [], {}, 0, 0.0

    async def one(i: int) -> None:
        nonlocal failed, cost
        t0 = time.perf_counter()
        try:
            res = await r.route({"model": "local-small", "messages": [{"role": "user", "content": f"q{i}"}]})
        except NoRouteError:
            failed += 1
            return
        latencies.append((time.perf_counter() - t0) * SCALE)
        served[res.served_model] = served.get(res.served_model, 0) + 1
        cost += res.shadow_cost_usd

    tasks, n, t_end = [], 0, time.perf_counter() + seconds / SCALE
    while time.perf_counter() < t_end:
        tasks.append(asyncio.ensure_future(one(n)))
        n += 1
        await asyncio.sleep(arrivals.expovariate(rate * SCALE))
    await asyncio.gather(*tasks)
    latencies.sort()
    pct = lambda q: round(latencies[min(len(latencies) - 1, int(q * len(latencies)))], 1)  # noqa: E731
    return {"requests": n, "timed_out": failed, "p50_s": pct(0.5), "p95_s": pct(0.95),
            "served_local": served.get("local-small", 0), "served_cloud": n - failed - served.get("local-small", 0),
            "shadow_usd": round(cost, 4)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rate", type=float, default=2.0, help="requests per second")
    ap.add_argument("--seconds", type=float, default=120)
    ap.add_argument("--seed", type=int, default=11)
    a = ap.parse_args()
    before = asyncio.run(run(None, a.rate, a.seconds, a.seed))
    after = asyncio.run(run(2, a.rate, a.seconds, a.seed))
    print(f"{'':14}{'no limit':>10}{'limit 2':>10}")
    for k in before:
        print(f"{k:14}{before[k]:>10}{after[k]:>10}")


if __name__ == "__main__":
    main()
