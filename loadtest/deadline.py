"""How long can one request take when every provider hangs? Before and after request deadlines.

Every upstream accepts the call and never answers. A request for `strong` walks its fallback chain
(strong on Gemini, big-open on Groq, backup on OpenRouter, fast on Groq), waiting out each provider's own
timeout. Real time, so provider timeouts are scaled down by --scale (default 1/20) to keep the run short;
the table scales the numbers back up.

    python loadtest/deadline.py
"""

from __future__ import annotations

import argparse
import asyncio
import os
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


async def hang(request: httpx.Request) -> httpx.Response:
    await asyncio.sleep(3600)
    return httpx.Response(200)


async def run(deadline_s: float | None, scale: float) -> tuple[float, int]:
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        os.environ.setdefault(var, "sim")
    s = load_settings(ROOT / "config/providers.yaml")
    s.cache["enabled"] = False
    for p in s.providers.values():
        p.timeout_s *= scale
    s.reliability["deadline_s"] = deadline_s * scale if deadline_s else None
    calls = 0

    async def counting(request):
        nonlocal calls
        calls += 1
        return await hang(request)

    r = Router(s, ProviderClient(httpx.AsyncClient(transport=httpx.MockTransport(counting))), state=LocalState())
    t0 = time.perf_counter()
    try:
        await r.route({"model": "strong", "messages": [{"role": "user", "content": "hi"}]})
    except NoRouteError:
        pass
    return (time.perf_counter() - t0) / scale, calls


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--scale", type=float, default=0.05)
    p.add_argument("--deadline", type=float, default=90)
    args = p.parse_args()
    print("| Deadline | Time until the client hears back | Upstream calls |")
    print("|---|---|---|")
    for d in (None, args.deadline, 30):
        took, calls = await run(d, args.scale)
        print(f"| {'none (before)' if d is None else f'{d:g} s'} | {took:.0f} s | {calls} |")


if __name__ == "__main__":
    asyncio.run(main())
