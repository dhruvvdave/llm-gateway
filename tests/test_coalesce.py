"""Request coalescing: identical cacheable requests in flight at the same time share one upstream call."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from test_gateway import ROOT
from test_hedge import GEMINI, GROQ, SlowUpstreams

from gateway.config import load_settings
from gateway.providers import ProviderClient
from gateway.router import NoRouteError, Router
from gateway.state import LocalState


@pytest.fixture
def make(monkeypatch):
    for var in ("GROQ_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.setenv(var, "test")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.local/v1")

    def build(behaviour, cache=True, deadline=None):
        s = load_settings(ROOT / "config/providers.yaml")
        s.cache["enabled"] = cache
        s.reliability["deadline_s"] = deadline
        for p in s.providers.values():
            p.limits = {}
        up = SlowUpstreams(behaviour)
        r = Router(s, ProviderClient(httpx.AsyncClient(transport=httpx.MockTransport(up.handler))), state=LocalState())
        return r, up

    return build


def ask(r, content="hi", model="strong", **extra):
    return r.route({"model": model, "messages": [{"role": "user", "content": content}], **extra})


async def test_identical_concurrent_requests_share_one_call(make):
    r, up = make({GEMINI: (0.1, 200)})
    results = await asyncio.gather(*(ask(r) for _ in range(10)))
    assert up.calls == [GEMINI]
    leaders = [x for x in results if not x.cache_hit]
    assert len(leaders) == 1 and leaders[0].shadow_cost_usd > 0
    followers = [x for x in results if x.cache_hit]
    assert len(followers) == 9
    assert all(f.trace == ["coalesced:strong"] and f.shadow_cost_usd == 0 and f.attempts == 0 for f in followers)
    assert all(f.body == leaders[0].body for f in followers)


async def test_different_requests_not_coalesced(make):
    r, up = make({GEMINI: (0.05, 200)})
    await asyncio.gather(ask(r, "a"), ask(r, "b"), ask(r, "a", max_tokens=5))
    assert len(up.calls) == 3


async def test_sampling_and_cache_off_not_coalesced(make):
    r, up = make({GEMINI: (0.05, 200)})
    await asyncio.gather(*(ask(r, temperature=0.7) for _ in range(3)))
    assert len(up.calls) == 3
    r, up = make({GEMINI: (0.05, 200)}, cache=False)
    await asyncio.gather(*(ask(r) for _ in range(3)))
    assert len(up.calls) == 3


async def test_leader_failure_followers_try_themselves(make):
    # Every provider in strong's chain fails: the leader errors, then each follower makes its own attempt.
    r, up = make({GEMINI: (0.05, 400), GROQ: (0, 400), "openrouter.ai": (0, 400)})
    results = await asyncio.gather(*(ask(r) for _ in range(3)), return_exceptions=True)
    assert all(isinstance(x, NoRouteError) for x in results)
    assert up.calls.count(GEMINI) == 3


async def test_follower_respects_its_own_deadline(make):
    r, _ = make({GEMINI: (0.5, 200)})
    leader = asyncio.ensure_future(ask(r))
    await asyncio.sleep(0.01)
    with pytest.raises(NoRouteError) as e:
        await r.route({"model": "strong", "messages": [{"role": "user", "content": "hi"}]}, deadline_s=0.1)
    assert e.value.deadline
    assert not (await leader).cache_hit  # the leader is unaffected


async def test_cancelled_leader_releases_followers(make):
    r, up = make({GEMINI: (0.3, 200)})
    leader = asyncio.ensure_future(ask(r))
    await asyncio.sleep(0.01)
    follower = asyncio.ensure_future(ask(r))
    await asyncio.sleep(0.01)
    leader.cancel()  # the client went away
    res = await follower
    assert not res.cache_hit and up.calls == [GEMINI, GEMINI]
    assert r._inflight == {}
