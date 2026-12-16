"""Retry budget: retries stay under a share of first attempts, per provider."""

from __future__ import annotations

import httpx
import pytest
from test_gateway import ROOT, completion

from gateway.config import load_settings
from gateway.limiter import RetryBudget
from gateway.providers import ProviderClient
from gateway.router import Router
from gateway.state import LocalState

GEMINI = "generativelanguage.googleapis.com"


def test_budget_math():
    b = RetryBudget(0.2, burst=2)
    assert b.try_spend() and b.try_spend()  # starts full
    assert not b.try_spend()
    for _ in range(5):
        b.on_first_attempt()  # 5 x 0.2 = one retry earned
    assert b.try_spend() and not b.try_spend()
    for _ in range(100):
        b.on_first_attempt()
    assert b.balance == 2  # capped at burst


@pytest.fixture
def make(monkeypatch):
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(var, "test")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.local/v1")

    def build(budget):
        s = load_settings(ROOT / "config/providers.yaml")
        s.cache["enabled"] = False
        s.reliability["retry_budget"] = budget
        s.reliability["backoff_base_s"] = 0
        s.reliability["breaker"] = {"failure_threshold": 10_000}
        for p in s.providers.values():
            p.limits = {}
        calls = []

        def handler(request):
            calls.append(request.url.host)
            if request.url.host == GEMINI:
                return httpx.Response(500, json={"error": {"message": "down"}})
            return httpx.Response(200, json=completion("ok"))

        r = Router(s, ProviderClient(httpx.AsyncClient(transport=httpx.MockTransport(handler))), state=LocalState())
        return r, calls

    return build


async def ask(r):
    return await r.route({"model": "strong", "messages": [{"role": "user", "content": "hi"}]})


async def test_without_budget_every_failure_is_retried(make):
    r, calls = make(None)
    for _ in range(50):
        assert (await ask(r)).served_model == "big-open"
    assert calls.count(GEMINI) == 150  # 1 + 2 retries each


async def test_budget_caps_retries(make):
    r, calls = make(0.2)
    results = [await ask(r) for _ in range(50)]
    assert all(x.served_model == "big-open" for x in results)
    # The initial burst of 10, then about one retry per 5 first attempts: about 70 calls, not 150.
    assert 65 <= calls.count(GEMINI) <= 72
    assert any("retry budget spent" in t for x in results for t in x.trace)


def test_config_default_is_on():
    s = load_settings(ROOT / "config/providers.yaml")
    assert float(s.reliability["retry_budget"]) == 0.2
