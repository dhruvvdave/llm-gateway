"""Retries against a provider that fails half its calls: unlimited (before) vs a 20% retry budget. In-process.

`strong` (Gemini) returns 500 on 50% of calls, its fallback `big-open` (Groq) is healthy. 2,000 requests,
20 at a time, real backoff (0.25 s, then 0.5 s) scaled down 10x. Every retry is one more call against a free
tier that is already struggling, and the client waits a backoff for it.

    python loadtest/retry_budget.py [--error-rate 0.5]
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

SCALE = 10
GEMINI = "generativelanguage.googleapis.com"


async def run(budget: float | None, error_rate: float, n: int, concurrency: int) -> dict:
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        os.environ.setdefault(var, "sim")
    os.environ.setdefault("OLLAMA_BASE_URL", "http://ollama.local/v1")
    s = load_settings(ROOT / "config/providers.yaml")
    s.cache["enabled"] = False
    s.reliability["retry_budget"] = budget
    s.reliability["backoff_base_s"] = 0.25 / SCALE
    for p in s.providers.values():
        p.limits = {}
    rng = random.Random(4)
    calls: dict[str, int] = {}

    async def upstream(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        calls[host] = calls.get(host, 0) + 1
        body = json.loads(request.content)
        await asyncio.sleep(rng.uniform(0.2, 0.6) / SCALE)
        if host == GEMINI and rng.random() < error_rate:
            return httpx.Response(500, json={"error": {"message": "internal"}})
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": body["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 60, "total_tokens": 100}})

    r = Router(s, ProviderClient(httpx.AsyncClient(transport=httpx.MockTransport(upstream))), state=LocalState())
    sem = asyncio.Semaphore(concurrency)
    lat, ok, served_strong = [], 0, 0

    async def one(i: int) -> None:
        nonlocal ok, served_strong
        async with sem:
            t0 = time.perf_counter()
            try:
                res = await r.route({"model": "strong", "messages": [{"role": "user", "content": f"q{i}"}]})
            except NoRouteError:
                return
            ok += 1
            served_strong += res.served_model == "strong"
            lat.append((time.perf_counter() - t0) * SCALE)

    await asyncio.gather(*(one(i) for i in range(n)))
    lat.sort()
    return {"served": ok, "served_by_strong": served_strong, "gemini_calls": calls.get(GEMINI, 0),
            "gemini_calls_per_req": round(calls.get(GEMINI, 0) / n, 2), "total_calls": sum(calls.values()),
            "p50_s": round(lat[len(lat) // 2], 2), "p95_s": round(lat[int(len(lat) * 0.95)], 2)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--error-rate", type=float, default=0.5)
    ap.add_argument("--n", type=int, default=2000)
    ap.add_argument("--budget", type=float, default=0.2)
    a = ap.parse_args()
    before = asyncio.run(run(None, a.error_rate, a.n, 20))
    after = asyncio.run(run(a.budget, a.error_rate, a.n, 20))
    print(f"{'':22}{'unlimited':>10}{f'budget {a.budget:g}':>12}")
    for k in before:
        print(f"{k:22}{before[k]:>10}{after[k]:>12}")


if __name__ == "__main__":
    main()
