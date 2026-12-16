"""Per-provider concurrency limits: past the limit a request waits briefly, then goes down its chain."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from test_gateway import ROOT
from test_hedge import GROQ, SlowUpstreams

from gateway.config import load_settings
from gateway.limiter import ConcurrencyLimit
from gateway.providers import ProviderClient
from gateway.router import Router
from gateway.state import LocalState

OLLAMA = "ollama.local"


@pytest.fixture
def make(monkeypatch):
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(var, "test")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.local/v1")

    def build(behaviour, concurrency=1, queue_ms=0.0):
        s = load_settings(ROOT / "config/providers.yaml")
        s.cache["enabled"] = False
        s.reliability["deadline_s"] = None
        for p in s.providers.values():
            p.limits = {}
        s.providers["ollama"].concurrency = concurrency
        s.providers["ollama"].queue_ms = queue_ms
        up = SlowUpstreams(behaviour)
        r = Router(s, ProviderClient(httpx.AsyncClient(transport=httpx.MockTransport(up.handler))), state=LocalState())
        return r, up

    return build


def ask(r, content="hi", **kw):
    return r.route({"model": "local-small", "messages": [{"role": "user", "content": content}]}, **kw)


async def test_limit_spills_to_next_model(make):
    r, up = make({OLLAMA: (0.2, 200)}, concurrency=2)
    results = await asyncio.gather(*(ask(r, str(i)) for i in range(5)))
    served = sorted(x.served_model for x in results)
    assert served == ["fast", "fast", "fast", "local-small", "local-small"]
    assert up.calls.count(OLLAMA) == 2 and up.calls.count(GROQ) == 3
    spilled = [x for x in results if x.served_model == "fast"]
    assert all("busy (2 calls open)" in x.trace[0] for x in spilled)
    assert r.slots["ollama"].in_use() == 0


async def test_short_queue_waits_for_a_slot(make):
    r, up = make({OLLAMA: (0.05, 200)}, concurrency=1, queue_ms=500)
    results = await asyncio.gather(*(ask(r, str(i)) for i in range(3)))
    assert all(x.served_model == "local-small" for x in results)
    assert up.calls == [OLLAMA] * 3


async def test_no_limit_no_change(make):
    r, _ = make({OLLAMA: (0.05, 200)}, concurrency=None)
    results = await asyncio.gather(*(ask(r, str(i)) for i in range(5)))
    assert all(x.served_model == "local-small" for x in results)
    assert "ollama" not in r.slots


async def test_failed_call_frees_its_slot(make):
    r, _ = make({OLLAMA: (0, 500)}, concurrency=1)
    res = await ask(r)
    assert res.served_model == "fast"
    assert r.slots["ollama"].in_use() == 0


async def test_cancelled_call_frees_its_slot(make):
    r, _ = make({OLLAMA: (5, 200)}, concurrency=1)
    task = asyncio.ensure_future(ask(r))
    await asyncio.sleep(0.05)
    assert r.slots["ollama"].in_use() == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert r.slots["ollama"].in_use() == 0


async def test_stream_holds_slot_until_released(make):
    r, _ = make({OLLAMA: (0, 200)}, concurrency=1)
    res = await ask(r, stream=True)
    assert res.served_model == "local-small" and res.release is not None
    assert r.slots["ollama"].in_use() == 1  # still generating
    second = await ask(r, "other", stream=True)
    assert second.served_model == "fast"
    res.release()
    assert r.slots["ollama"].in_use() == 0


async def test_lease_expires():
    now = [0.0]
    lim = ConcurrencyLimit(1, max_hold_s=10, clock=lambda: now[0])
    assert lim.try_acquire() is not None
    assert lim.try_acquire() is None
    now[0] = 11  # the holder never gave it back
    assert lim.try_acquire() is not None


async def test_waiter_wakes_on_release():
    lim = ConcurrencyLimit(1)
    first = lim.try_acquire()
    waiter = asyncio.ensure_future(lim.acquire(1.0))
    await asyncio.sleep(0.01)
    lim.release(first)
    assert await asyncio.wait_for(waiter, 0.2) is not None


def test_config_validation(tmp_path):
    src = (ROOT / "config/providers.yaml").read_text().replace("${OLLAMA_CONCURRENCY:-}", "0")
    (tmp_path / "p.yaml").write_text(src)
    with pytest.raises(ValueError, match="concurrency"):
        load_settings(tmp_path / "p.yaml")
