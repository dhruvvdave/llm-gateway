"""How far off was shadow cost for an app with a long, fixed system prompt? In-process, simulated.

A realistic classifier sends the same long system prompt (instructions, category definitions, examples)
with every request, and providers cache that prefix: Groq bills cached prompt tokens at about half price,
Gemini at a tenth. A fake upstream reports cached tokens the way they do (prompt_tokens_details.cached_tokens,
whole 128-token blocks of the shared prefix, from the second request on). The gateway's shadow cost is
compared with what the provider would actually bill, pricing cached tokens at full price (before) and at
the cached price (after).

    python loadtest/cached_pricing.py                      # 1,500-token system prompt, 1,000 requests
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gateway.config import load_settings
from gateway.providers import ProviderClient
from gateway.router import Router
from gateway.state import LocalState


async def run(model: str, system_tokens: int, n: int, use_cached_price: bool) -> tuple[float, float]:
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY"):
        os.environ.setdefault(var, "sim")
    s = load_settings(ROOT / "config/providers.yaml")
    s.cache["enabled"] = False
    for p in s.providers.values():
        p.limits = {}
    m = s.models[model]
    billed_price = m.price_cached_input
    if not use_cached_price:
        m.price_cached_input = None
    seen = 0
    billed = 0.0

    async def upstream(request: httpx.Request) -> httpx.Response:
        nonlocal seen, billed
        user_tokens, out = 30, 20
        prompt = system_tokens + user_tokens
        cached = (system_tokens // 128) * 128 if seen else 0
        seen += 1
        billed += ((prompt - cached) * m.price_input + cached * billed_price + out * m.price_output) / 1e6
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": m.upstream,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "groceries"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": out, "total_tokens": prompt + out,
                      "prompt_tokens_details": {"cached_tokens": cached}},
        })

    r = Router(s, ProviderClient(httpx.AsyncClient(transport=httpx.MockTransport(upstream))), state=LocalState())
    shadow = 0.0
    for i in range(n):
        res = await r.route({"model": model, "messages": [{"role": "system", "content": "s"},
                                                          {"role": "user", "content": f"q{i}"}]})
        shadow += res.shadow_cost_usd
    return shadow / n * 1000, billed / n * 1000


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--system-tokens", type=int, default=1500)
    p.add_argument("-n", type=int, default=1000)
    args = p.parse_args()
    print("| Model | Provider would bill / 1k req | Shadow cost before | Error | Shadow cost after | Error |")
    print("|---|---|---|---|---|---|")
    for model in ("fast", "strong"):
        before, billed = await run(model, args.system_tokens, args.n, False)
        after, _ = await run(model, args.system_tokens, args.n, True)
        print(f"| {model} | ${billed:.4f} | ${before:.4f} | {(before - billed) / billed:+.0%} | "
              f"${after:.4f} | {(after - billed) / billed:+.0%} |")


if __name__ == "__main__":
    asyncio.run(main())
