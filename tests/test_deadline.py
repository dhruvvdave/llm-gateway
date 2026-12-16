"""Request deadlines: one clock for the whole request, across retries, fallbacks and cascade steps."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from test_gateway import ROOT, completion
from test_hedge import GEMINI, GROQ, SlowUpstreams

from gateway.breaker import State
from gateway.config import load_settings
from gateway.main import create_app
from gateway.providers import ProviderClient
from gateway.router import NoRouteError, Router
from gateway.state import LocalState

HANG = (30.0, 200)


@pytest.fixture
def keys(monkeypatch, tmp_path):
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(var, "test")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.local/v1")
    monkeypatch.setenv("GATEWAY_DB", str(tmp_path / "req.db"))


def settings(deadline=None, gemini_timeout=None):
    s = load_settings(ROOT / "config/providers.yaml")
    s.cache["enabled"] = False
    s.reliability["deadline_s"] = deadline
    if gemini_timeout is not None:
        s.providers["gemini"].timeout_s = gemini_timeout
    return s


def router(behaviour, **kw):
    up = SlowUpstreams(behaviour)
    r = Router(settings(**kw), ProviderClient(httpx.AsyncClient(transport=httpx.MockTransport(up.handler))),
               state=LocalState())
    return r, up


def ask(r, model="strong", **kw):
    return r.route({"model": model, "messages": [{"role": "user", "content": "hi"}]}, **kw)


async def test_everything_hangs_request_ends_at_deadline(keys):
    r, up = router({GEMINI: HANG, GROQ: HANG, "openrouter.ai": HANG}, deadline=0.3)
    t0 = time.perf_counter()
    with pytest.raises(NoRouteError) as e:
        await ask(r)
    assert 0.25 < time.perf_counter() - t0 < 0.6
    assert e.value.deadline and "deadline exceeded" in str(e.value)
    assert up.calls == [GEMINI]  # the rest of the chain wasn't walked
    # Cut short by the deadline, not Gemini's own 60 s timeout: the breaker doesn't hold it against Gemini.
    assert await r.breakers["gemini"].state() is State.CLOSED
    assert r.breakers["gemini"].core.failures == 0


async def test_provider_timeout_inside_deadline_still_falls_back(keys):
    r, _ = router({GEMINI: HANG}, deadline=2.0, gemini_timeout=0.1)
    res = await ask(r)
    assert res.served_model == "big-open"
    assert r.breakers["gemini"].core.failures == 1  # its own timeout: counted


async def test_per_request_deadline_overrides_default(keys):
    r, _ = router({GEMINI: HANG}, deadline=None)
    t0 = time.perf_counter()
    with pytest.raises(NoRouteError):
        await ask(r, deadline_s=0.2)
    assert time.perf_counter() - t0 < 0.5


async def test_no_deadline_no_change(keys):
    r, _ = router({GEMINI: (0.05, 200)}, deadline=None)
    res = await ask(r)
    assert res.served_model == "strong"


async def test_backoff_that_would_overrun_is_skipped(keys):
    r, up = router({GEMINI: (0.0, 500)}, deadline=0.5)
    r.backoff = 10  # a retry would wait 10 s
    res = await ask(r)
    assert res.served_model == "big-open" and up.calls.count(GEMINI) == 1


async def test_cascade_keeps_the_cheap_answer_when_escalation_runs_out_of_time(keys):
    class Unsure(SlowUpstreams):
        async def handler(self, request):
            if request.url.host == GROQ:
                return httpx.Response(200, json=completion('{"category": "dining", "confidence": 0.3}'))
            return await super().handler(request)

    up = Unsure({GEMINI: HANG, "openrouter.ai": HANG})
    r = Router(settings(deadline=0.3), ProviderClient(httpx.AsyncClient(transport=httpx.MockTransport(up.handler))),
               state=LocalState())
    res = await r.route({"model": "auto", "messages": [{"role": "user", "content": "hi"}]}, policy="cascade")
    assert res.served_model == "fast"
    assert any("deadline" in t for t in res.trace)


def test_api_504_and_header_validation(keys):
    up = SlowUpstreams({GEMINI: HANG, GROQ: HANG, "openrouter.ai": HANG})
    app = create_app(settings(deadline=None), transport=httpx.MockTransport(up.handler))
    body = {"model": "strong", "messages": [{"role": "user", "content": "hi"}]}
    with TestClient(app) as client:
        r = client.post("/v1/chat/completions", json=body, headers={"x-request-timeout": "0.2"})
        assert r.status_code == 504 and r.json()["error"]["type"] == "timeout"
        for bad in ("0", "-1", "abc", "601"):
            r = client.post("/v1/chat/completions", json=body, headers={"x-request-timeout": bad})
            assert r.status_code == 400


async def test_deadline_is_not_sent_upstream_or_in_cache_key(keys):
    seen = []

    async def handler(request):
        seen.append(request.content)
        return httpx.Response(200, json=completion("ok"))

    s = settings(deadline=5)
    s.cache["enabled"] = True
    r = Router(s, ProviderClient(httpx.AsyncClient(transport=httpx.MockTransport(handler))), state=LocalState())
    a = await ask(r)
    await asyncio.sleep(0.01)
    b = await ask(r)
    assert b"_deadline" not in seen[0] and len(seen) == 1 and b.cache_hit and not a.cache_hit
