"""Does x-max-cost-usd hold? A simulated mix of prompt lengths against a per-request cap. In-process.

1,000 requests for `strong` with prompts from 50 to 3,000 tokens and max_tokens 200; the fake upstream
answers with a random length up to max_tokens. Run without a cap (before) and with x-max-cost-usd (after).

    python loadtest/cost_cap.py --cap 0.0005
"""

from __future__ import annotations

import argparse
import asyncio
import json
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


async def run(cap: float | None, n: int) -> dict:
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        os.environ.setdefault(var, "sim")
    os.environ.setdefault("OLLAMA_BASE_URL", "http://ollama.local/v1")
    s = load_settings(ROOT / "config/providers.yaml")
    s.cache["enabled"] = False
    for p in s.providers.values():
        p.limits = {}
    rng = random.Random(3)

    async def upstream(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        prompt = max(1, len(body["messages"][-1]["content"]) // 4)
        out = rng.randint(1, body.get("max_tokens") or 200)
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": body["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": out, "total_tokens": prompt + out}})

    r = Router(s, ProviderClient(httpx.AsyncClient(transport=httpx.MockTransport(upstream))), state=LocalState())
    costs, models, refused = [], {}, 0
    lengths = random.Random(5)
    for _ in range(n):
        content = "x" * (4 * lengths.randint(50, 3000))
        try:
            res = await r.route({"model": "strong", "max_tokens": 200, "messages": [{"role": "user", "content": content}]},
                                max_cost_usd=cap)
        except NoRouteError:
            refused += 1
            continue
        costs.append(res.shadow_cost_usd)
        models[res.served_model] = models.get(res.served_model, 0) + 1
    over = sum(c > cap for c in costs) if cap else sum(c > 0.0005 for c in costs)
    return {"served": len(costs), "refused": refused, "over": over, "max": max(costs), "mean": sum(costs) / len(costs),
            "models": models}


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--cap", type=float, default=0.0005)
    p.add_argument("-n", type=int, default=1000)
    args = p.parse_args()
    print("| Cap | Served | Refused | Over the cap | Most expensive | Mean | Served by |")
    print("|---|---|---|---|---|---|---|")
    for cap in (None, args.cap):
        r = await run(cap, args.n)
        mix = ", ".join(f"{m} {c}" for m, c in sorted(r["models"].items(), key=lambda x: -x[1]))
        print(f"| {'none (before)' if cap is None else f'${cap:g}'} | {r['served']} | {r['refused']} | "
              f"{r['over']} | ${r['max']:.6f} | ${r['mean']:.6f} | {mix} |")


if __name__ == "__main__":
    asyncio.run(main())
