"""Stale-if-error: when no model can answer, an expired cached answer to the same request beats a 503."""

from __future__ import annotations

import httpx
import pytest
from test_gateway import ROOT, completion

from gateway.config import load_settings
from gateway.providers import ProviderClient
from gateway.router import NoRouteError, Router
from gateway.state import LocalState


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def make(monkeypatch):
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(var, "test")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.local/v1")

    def build(stale_s):
        s = load_settings(ROOT / "config/providers.yaml")
        s.cache.update(enabled=True, ttl_s=60, stale_if_error_s=stale_s)
        s.reliability.update(backoff_base_s=0, retry_budget=None)
        for p in s.providers.values():
            p.limits = {}
        up = {"down": False}

        def handler(request):
            if up["down"]:
                return httpx.Response(503, json={"error": {"message": "overloaded"}})
            return httpx.Response(200, json=completion("cached answer"))

        clock = Clock()
        r = Router(s, ProviderClient(httpx.AsyncClient(transport=httpx.MockTransport(handler))),
                   state=LocalState(clock))
        return r, up, clock

    return build


def ask(r, content="hi"):
    return r.route({"model": "strong", "messages": [{"role": "user", "content": content}]})


async def test_outage_serves_stale_answer(make):
    r, up, clock = make(3600)
    first = await ask(r)
    assert not first.cache_hit
    clock.t += 120  # cache entry expired
    up["down"] = True  # and every provider is down
    res = await ask(r)
    assert res.cache_hit and res.trace[-1] == "stale:strong" and res.shadow_cost_usd == 0
    assert res.body["choices"][0]["message"]["content"] == "cached answer"
    with pytest.raises(NoRouteError):
        await ask(r, "never asked before")  # nothing to fall back on


async def test_providers_up_never_get_stale(make):
    r, up, clock = make(3600)
    await ask(r)
    clock.t += 120
    res = await ask(r)
    assert not res.cache_hit and res.trace[-1] == "served:strong"  # a fresh call, not the old answer


async def test_off_by_default_behaviour(make):
    r, up, clock = make(0)
    await ask(r)
    clock.t += 120
    up["down"] = True
    with pytest.raises(NoRouteError):
        await ask(r)
