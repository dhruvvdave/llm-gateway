"""How many prompts reach a model that can't hold them? In-process.

Ollama gives a model 4k tokens of context on a laptop and silently cuts anything longer, so the model
answers a different question than the one asked. Long prompts reach `local-small` when a client asks for
it, when a key near its budget is downgraded to it, or as a fallback for `fast`. 1,000 chat requests for
`local-small` with prompt lengths log-normal around 1,500 tokens (max_tokens 300), before and after the
gateway knew each model's context window.

    python loadtest/context.py
"""

from __future__ import annotations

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
from gateway.router import Router
from gateway.state import LocalState


async def run(context_known: bool, n: int) -> dict:
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        os.environ.setdefault(var, "sim")
    os.environ["OLLAMA_BASE_URL"] = "http://ollama.local/v1"
    s = load_settings(ROOT / "config/providers.yaml")
    s.cache["enabled"] = False
    for p in s.providers.values():
        p.limits = {}
    if not context_known:
        for m in s.models.values():
            m.context = None
    truncated = 0

    async def upstream(request: httpx.Request) -> httpx.Response:
        nonlocal truncated
        body = json.loads(request.content)
        prompt = len(body["messages"][-1]["content"]) // 4
        if request.url.host == "ollama.local" and prompt + body.get("max_tokens", 0) > 4096:
            truncated += 1  # what Ollama would do: keep the end of the prompt, drop the start, say nothing
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": body["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": 100, "total_tokens": prompt + 100}})

    r = Router(s, ProviderClient(httpx.AsyncClient(transport=httpx.MockTransport(upstream))), state=LocalState())
    rng = random.Random(9)
    served, cost = {}, 0.0
    for _ in range(n):
        tokens = int(min(60000, rng.lognormvariate(7.3, 0.8)))
        res = await r.route({"model": "local-small", "max_tokens": 300,
                             "messages": [{"role": "user", "content": "x" * (4 * tokens)}]})
        served[res.served_model] = served.get(res.served_model, 0) + 1
        cost += res.shadow_cost_usd
    return {"requests": n, "silently_truncated": truncated, "served_local": served.get("local-small", 0),
            "served_fast": served.get("fast", 0), "shadow_usd": round(cost, 4)}


def main() -> None:
    before = asyncio.run(run(False, 1000))
    after = asyncio.run(run(True, 1000))
    print(f"{'':20}{'unknown':>10}{'known':>10}")
    for k in before:
        print(f"{k:20}{before[k]:>10}{after[k]:>10}")


if __name__ == "__main__":
    main()
