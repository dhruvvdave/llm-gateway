"""How many upstream calls does coalescing save on top of the response cache? In-process.

A burst of identical questions (a page that asks the same thing for every user, a client retrying,
a double click) arrives faster than the provider answers. The cache only helps after the first answer
is back; coalescing makes the requests that arrive before that wait for the one already in flight.

1,000 requests over 10 s, Poisson arrivals, 80% drawn from 40 popular prompts (Zipf) and 20% unique,
upstream latency 0.8-2.5 s. Run with the cache only (before) and cache + coalescing (after).

    python loadtest/coalesce.py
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
from gateway.router import Router
from gateway.state import LocalState


async def run(coalesce: bool, n: int, seconds: float, seed: int) -> dict:
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        os.environ.setdefault(var, "sim")
    os.environ.setdefault("OLLAMA_BASE_URL", "http://ollama.local/v1")
    s = load_settings(ROOT / "config/providers.yaml")
    s.cache["enabled"] = True
    for p in s.providers.values():
        p.limits = {}
    lat = random.Random(seed + 1)
    calls = 0

    async def upstream(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(request.content)
        await asyncio.sleep(lat.uniform(0.8, 2.5))
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": body["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 120, "total_tokens": 160}})

    r = Router(s, ProviderClient(httpx.AsyncClient(transport=httpx.MockTransport(upstream))), state=LocalState())
    if not coalesce:
        r._coalesce_key = lambda *a: None
    rng = random.Random(seed)
    weights = [1 / (k + 1) for k in range(40)]

    def prompt(i: int) -> str:
        if rng.random() < 0.2:
            return f"unique question {i}"
        return f"popular question {rng.choices(range(40), weights)[0]}"

    latencies, costs, hits, coalesced = [], [], 0, 0

    async def one(i: int, content: str) -> None:
        nonlocal hits, coalesced
        t0 = time.perf_counter()
        res = await r.route({"model": "strong", "messages": [{"role": "user", "content": content}]})
        latencies.append(time.perf_counter() - t0)
        costs.append(res.shadow_cost_usd)
        hits += res.cache_hit and res.trace[0].startswith("cache:")
        coalesced += res.cache_hit and res.trace[0].startswith("coalesced:")

    tasks, rate = [], n / seconds
    for i in range(n):
        tasks.append(asyncio.ensure_future(one(i, prompt(i))))
        await asyncio.sleep(rng.expovariate(rate))
    await asyncio.gather(*tasks)
    latencies.sort()
    return {"upstream_calls": calls, "cache_hits": hits, "coalesced": coalesced,
            "shadow_usd": round(sum(costs), 4), "p90_s": round(latencies[int(n * 0.9)], 2)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=1000)
    ap.add_argument("--seconds", type=float, default=10)
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args()
    before = asyncio.run(run(False, a.n, a.seconds, a.seed))
    after = asyncio.run(run(True, a.n, a.seconds, a.seed))
    print(f"{'':16}{'cache only':>12}{'+ coalescing':>14}")
    for k in before:
        print(f"{k:16}{before[k]:>12}{after[k]:>14}")


if __name__ == "__main__":
    main()
