"""Hedged requests: a second call once the first is slow, first answer wins, the loser is cancelled."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from test_gateway import ROOT, completion

from gateway.breaker import State
from gateway.config import load_settings
from gateway.providers import ProviderClient
from gateway.router import NoRouteError, Router
from gateway.state import LocalState

GEMINI, GROQ = "generativelanguage.googleapis.com", "api.groq.com"


class SlowUpstreams:
    """Per host: (delay in s, status). Records calls and which ones were cancelled mid-flight."""

    def __init__(self, behaviour: dict[str, tuple[float, int]]):
        self.behaviour = behaviour
        self.calls: list[str] = []
        self.cancelled: list[str] = []

    async def handler(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.calls.append(host)
        delay, status = self.behaviour.get(host, (0, 200))
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            self.cancelled.append(host)
            raise
        if status != 200:
            return httpx.Response(status, json={"error": {"message": "boom"}})
        json.loads(request.content)
        return httpx.Response(200, json=completion(f"from {host}"))


@pytest.fixture
def make_router(monkeypatch, tmp_path):
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(var, "test")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.local/v1")

    def make(behaviour, after_ms=50, hedge_to="big-open"):
        settings = load_settings(ROOT / "config/providers.yaml")
        settings.cache["enabled"] = False
        settings.reliability["backoff_base_s"] = 0
        for p in settings.providers.values():
            p.limits = {}  # free-tier quotas would turn later calls into fallbacks
        strong = settings.models["strong"]
        strong.hedge_after_ms, strong.hedge_to = after_ms, hedge_to
        up = SlowUpstreams(behaviour)
        router = Router(settings, ProviderClient(httpx.AsyncClient(transport=httpx.MockTransport(up.handler))),
                        state=LocalState())
        return router, up

    return make


def ask(router, model="strong"):
    return router.route({"model": model, "messages": [{"role": "user", "content": "hi"}]})


async def test_fast_answer_sends_no_hedge(make_router):
    router, up = make_router({GEMINI: (0.0, 200)})
    res = await ask(router)
    assert res.served_model == "strong" and up.calls == [GEMINI]
    assert not any(t.startswith("hedge:") for t in res.trace)


async def test_slow_first_call_loses_to_hedge_and_is_cancelled(make_router):
    router, up = make_router({GEMINI: (1.0, 200), GROQ: (0.0, 200)})
    t0 = asyncio.get_running_loop().time()
    res = await ask(router)
    assert asyncio.get_running_loop().time() - t0 < 0.5
    assert res.served_model == "big-open" and res.provider == "groq"
    assert "hedge:strong->big-open:hedge_won" in res.trace
    assert res.attempts == 2
    await asyncio.sleep(0)  # let the cancellation reach the transport
    assert up.cancelled == [GEMINI]
    # The cancelled Gemini call is charged its prompt tokens (estimated), on top of big-open's answer.
    assert res.shadow_cost_usd > (100 * 0.15 + 20 * 0.60) / 1e6
    assert await router.breakers["gemini"].state() is State.CLOSED


async def test_first_call_can_still_win_after_hedge_starts(make_router):
    router, up = make_router({GEMINI: (0.1, 200), GROQ: (1.0, 200)})
    res = await ask(router)
    assert res.served_model == "strong" and "hedge:strong->big-open:first_won" in res.trace
    await asyncio.sleep(0)
    assert up.cancelled == [GROQ]


async def test_failed_hedge_waits_for_first(make_router):
    router, _ = make_router({GEMINI: (0.2, 200), GROQ: (0.0, 400)})
    res = await ask(router)
    assert res.served_model == "strong"
    assert res.trace[0].startswith("big-open attempt 1: groq") and res.trace[-1].endswith("first_won")


async def test_hedge_has_no_fallback_of_its_own(make_router):
    # Hedge to the same model: one more Gemini call, never Gemini's fallbacks.
    router, up = make_router({GEMINI: (0.2, 200)}, hedge_to=None)
    res = await ask(router)
    assert res.served_model == "strong" and up.calls == [GEMINI, GEMINI]


async def test_both_fail(make_router):
    router, _ = make_router({GEMINI: (0.1, 400), GROQ: (0.0, 400), "openrouter.ai": (0.0, 400)})
    with pytest.raises(NoRouteError) as e:
        await ask(router)
    assert "hedged with 'big-open'" in str(e.value)


async def test_streams_are_not_hedged(make_router):
    router, up = make_router({GEMINI: (0.1, 200)})
    payload = {"model": "strong", "messages": [{"role": "user", "content": "hi"}], "_stream": True}
    assert router.s.models["strong"].hedge_after_ms
    res = await router._call_hedged("strong", payload, 10)
    await res.stream.aclose()
    assert up.calls == [GEMINI]


def test_config_rejects_unknown_hedge_target(tmp_path):
    raw = (ROOT / "config/mock.yaml").read_text().replace(
        "    reasoning_budget: ${MOCK_REASONING_BUDGET:-0}",
        "    reasoning_budget: ${MOCK_REASONING_BUDGET:-0}\n    hedge: {after_ms: 100, to: nope}")
    p = tmp_path / "c.yaml"
    p.write_text(raw)
    with pytest.raises(ValueError, match="hedges to unknown model"):
        load_settings(p)


def test_config_hedge_off_when_empty(tmp_path):
    raw = (ROOT / "config/mock.yaml").read_text().replace(
        "    reasoning_budget: ${MOCK_REASONING_BUDGET:-0}",
        "    reasoning_budget: ${MOCK_REASONING_BUDGET:-0}\n    hedge: {after_ms: '${UNSET_HEDGE_VAR:-}'}")
    p = tmp_path / "c.yaml"
    p.write_text(raw)
    assert load_settings(p).models["mock-reasoner"].hedge_after_ms is None


async def test_auto_hedge_learns_then_hedges_slow_calls(make_router):
    router, up = make_router({GEMINI: (0.01, 200)}, after_ms=None)
    strong = router.s.models["strong"]
    strong.hedge_auto, strong.hedge_quantile = True, 0.9
    assert router.hedge_delay_ms(strong) is None  # nothing learned yet: no hedging
    for _ in range(25):
        await ask(router)
    assert up.calls == [GEMINI] * 25
    delay = router.hedge_delay_ms(strong)
    assert delay is not None and 50 <= delay < 100  # 10 ms calls, floored at 50 ms
    up.behaviour[GEMINI] = (1.0, 200)  # Gemini slows down
    res = await ask(router)
    assert res.served_model == "big-open" and "hedge:strong->big-open:hedge_won" in res.trace


async def test_auto_hedge_tracks_a_slower_provider(make_router):
    router, _ = make_router({GEMINI: (0.0, 200)}, after_ms=None)
    strong = router.s.models["strong"]
    strong.hedge_auto, strong.hedge_quantile = True, 0.9
    for _i in range(256):
        router._observe(strong, 100.0)
    assert router.hedge_delay_ms(strong) == 100.0
    for _i in range(256):  # the provider is now twice as slow; the old samples age out
        router._observe(strong, 200.0)
    assert router.hedge_delay_ms(strong) == 200.0


def test_config_auto(tmp_path):
    raw = (ROOT / "config/mock.yaml").read_text().replace(
        "    reasoning_budget: ${MOCK_REASONING_BUDGET:-0}",
        "    reasoning_budget: ${MOCK_REASONING_BUDGET:-0}\n    hedge: {after_ms: auto, quantile: 0.9}")
    p = tmp_path / "c.yaml"
    p.write_text(raw)
    m = load_settings(p).models["mock-reasoner"]
    assert m.hedge_auto and m.hedge_after_ms is None and m.hedge_quantile == 0.9
