"""Stale-if-error during outages: how many requests still get an answer? In-process, simulated clock.

A simulated day, one request every 10 s for `strong`, 70% drawn from 200 recurring questions (Zipf) and 30%
new. Twice that day every free tier behind it is unavailable for 30 minutes at once (Gemini overloaded,
Groq out of daily tokens, OpenRouter's free pool rate-limited). Cache TTL 1 hour. Before: those requests
get 503. After: cache.stale_if_error_s = 1 day, so a request seen before in the last day gets that answer.

    python loadtest/stale.py
"""

from __future__ import annotations

import asyncio
import os
import random
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gateway.config import load_settings
from gateway.providers import ProviderClient
from gateway.router import NoRouteError, Router
from gateway.state import LocalState

OUTAGES = [(9 * 3600, 9.5 * 3600), (17 * 3600, 17.5 * 3600)]


class Clock:
    t = 0.0

    def __call__(self) -> float:
        return self.t


async def run(stale_s: float) -> dict:
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        os.environ.setdefault(var, "sim")
    os.environ.setdefault("OLLAMA_BASE_URL", "http://ollama.local/v1")
    s = load_settings(ROOT / "config/providers.yaml")
    s.cache.update(enabled=True, ttl_s=3600, stale_if_error_s=stale_s, max_entries=5000)
    s.reliability.update(backoff_base_s=0, deadline_s=None)
    for p in s.providers.values():
        p.limits = {}
    clock = Clock()

    def upstream(request: httpx.Request) -> httpx.Response:
        if any(a <= clock.t < b for a, b in OUTAGES):
            return httpx.Response(503, json={"error": {"message": "unavailable"}})
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 60, "total_tokens": 100}})

    r = Router(s, ProviderClient(httpx.AsyncClient(transport=httpx.MockTransport(upstream))), state=LocalState(clock))
    r.sleep = lambda _s: asyncio.sleep(0)
    rng = random.Random(21)
    weights = [1 / (k + 1) for k in range(200)]
    during, failed, stale = 0, 0, 0
    for i in range(8640):
        clock.t = i * 10.0
        # Breakers use the same clock, so an outage opens them and they half-open 30 s after it ends.
        q = f"recurring {rng.choices(range(200), weights)[0]}" if rng.random() < 0.7 else f"new {i}"
        in_outage = any(a <= clock.t < b for a, b in OUTAGES)
        during += in_outage
        try:
            res = await r.route({"model": "strong", "messages": [{"role": "user", "content": q}]})
            stale += res.trace[-1].startswith("stale:")
        except NoRouteError:
            failed += 1
    return {"requests": 8640, "during_outages": during, "failed_503": failed, "served_stale": stale}


def main() -> None:
    before = asyncio.run(run(0))
    after = asyncio.run(run(86400))
    print(f"{'':16}{'off':>8}{'1 day':>8}")
    for k in before:
        print(f"{k:16}{before[k]:>8}{after[k]:>8}")


if __name__ == "__main__":
    main()
