"""Shared state (gateway/state.py): the same behaviour in memory and in Redis, and Redis shared by replicas.

Redis tests use fakeredis (with Lua) by default. Set TEST_REDIS_URL to run them against a real Redis,
as CI does.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import fakeredis
import httpx
import pytest
from fastapi.testclient import TestClient
from test_gateway import ROOT, FakeUpstreams, ask

from gateway import metrics
from gateway import state as state_mod
from gateway.auth import AuthConfig
from gateway.breaker import State
from gateway.config import load_settings
from gateway.main import create_app
from gateway.providers import UpstreamResult
from gateway.state import LocalState, RedisState, make_state

REAL_REDIS = os.environ.get("TEST_REDIS_URL")


class Clock:
    def __init__(self, t: float = 1_000_000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def redis_replicas():
    """A factory of RedisState objects that share one Redis, as separate gateway replicas would."""
    prefix = f"test-{uuid.uuid4().hex[:8]}:"
    server = fakeredis.FakeServer()

    def make(clock=None) -> RedisState:
        clock = clock or Clock()
        if REAL_REDIS:
            return RedisState(REAL_REDIS, prefix=prefix, clock=clock)
        client = fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
        return RedisState("redis://fake", prefix=prefix, clock=clock, client=client)

    return make


@pytest.fixture(params=["memory", "redis"])
def state(request, redis_replicas):
    """One state of each backend, driven by a fake clock, for behaviour both must share."""
    clock = Clock()
    st = LocalState(clock) if request.param == "memory" else redis_replicas(clock)
    return st, clock


# ---------- same behaviour on both backends ----------


async def test_breaker_lifecycle(state):
    st, clock = state
    b = st.breaker("p", failure_threshold=3, reset_after_s=10)
    for _ in range(2):
        assert await b.allow()
        assert await b.record_failure() is State.CLOSED
    assert await b.record_failure() is State.OPEN
    assert not await b.allow()
    clock.t += 10
    assert await b.state() is State.HALF_OPEN
    assert await b.allow()  # one probe
    assert not await b.allow()  # only one
    assert await b.record_failure() is State.OPEN  # probe failed: open for another window
    clock.t += 10
    assert await b.allow()
    await b.release()  # e.g. a 429: says nothing about health, frees the probe slot
    assert await b.allow()
    await b.record_success()
    assert await b.state() is State.CLOSED and await b.allow()


async def test_quota_windows_and_cooldown(state):
    st, clock = state
    q = st.quota("p", rpm=2, rpd=3, tpm=100)
    assert await q.acquire(40) and await q.acquire(40)
    assert not await q.acquire(1)  # rpm
    snap = await q.snapshot()
    assert (snap["rpm_used"], snap["tpm_used"], snap["rpd_used"]) == (2, 80, 2)
    clock.t += 61
    assert not await q.acquire(101)  # minute window rolled over; tpm still applies
    assert await q.acquire(100)
    assert not await q.acquire(1)  # rpd: 3 today
    clock.t += 86_400
    assert await q.acquire(1)
    await q.cooldown(5)
    assert not await q.acquire(1) and (await q.snapshot())["cooldown_s"] == 5
    await q.cooldown(1)  # a shorter cooldown never shortens a longer one
    clock.t += 4
    assert not await q.acquire(1)
    clock.t += 1.1
    assert await q.acquire(1)


async def test_quota_token_corrections(state):
    st, clock = state
    q = st.quota("p", rpm=None, rpd=None, tpm=1000)
    assert await q.acquire(600)  # reserve a worst case...
    assert not await q.acquire(600)
    await q.add_tokens(-500)  # ...the answer used 100
    assert (await q.snapshot())["tpm_used"] == 100
    assert await q.acquire(600)
    await q.add_tokens(300)  # an underestimate counts too
    assert (await q.snapshot())["tpm_used"] == 1000 and not await q.acquire(1)
    clock.t += 61
    assert (await q.snapshot())["tpm_used"] == 0


async def test_quota_daily_tokens(state):
    st, clock = state
    q = st.quota("p", rpm=None, rpd=None, tpm=None, tpd=1000)
    assert await q.acquire(600)
    clock.t += 3600
    assert not await q.acquire(500)  # the minute rolled over, the day didn't
    await q.add_tokens(-400)  # the first answer used 200
    snap = await q.snapshot()
    assert (snap["tpd_used"], snap["tpd_limit"]) == (200, 1000)
    assert await q.acquire(800)
    assert not await q.acquire(1)
    clock.t += 86_400 - 3600 + 60  # the first request's minute leaves the window; its later correction not yet
    assert (await q.snapshot())["tpd_used"] == 400
    clock.t += 3600
    assert (await q.snapshot())["tpd_used"] == 0 and await q.acquire(1000)


async def test_quota_daily_tokens_errs_high_at_the_edge(state):
    st, clock = state
    clock.t = 60 * 1000  # the start of a minute
    q = st.quota("p", rpm=None, rpd=None, tpm=None, tpd=100)
    clock.t += 30
    assert await q.acquire(100)
    clock.t += 86_400 - 1  # 24 h after the request but not after the end of its minute: still counted
    assert not await q.acquire(1)
    clock.t += 31
    assert await q.acquire(100)


async def test_quota_without_tpd_reports_none(state):
    st, _ = state
    q = st.quota("p", rpm=5, rpd=None, tpm=None)
    assert await q.acquire(10)
    snap = await q.snapshot()
    assert snap["tpd_limit"] is None and snap["rpm_used"] == 1


async def test_unlimited_quota_still_honours_cooldown(state):
    st, clock = state
    q = st.quota("p", rpm=None, rpd=None, tpm=None)
    assert await q.acquire(10**6)
    await q.cooldown(30)
    assert not await q.acquire(1)
    clock.t += 31
    assert await q.acquire(1)


async def test_spend_per_key_per_utc_day(state):
    st, clock = state
    clock.t = 86_400 * 20_000 + 100
    sp = st.spend()
    await sp.add("a", 0.25)
    await sp.add("a", 0.5)
    await sp.add("b", 1.0)
    await sp.add("a", 0.0)
    assert await sp.spent("a") == pytest.approx(0.75) and await sp.spent("b") == pytest.approx(1.0)
    assert sp.seconds_to_reset() == pytest.approx(86_300)
    clock.t += 86_300
    assert await sp.spent("a") == 0.0


async def test_rate_limiter_window(state):
    st, clock = state
    rl = st.rate_limiter(2)
    assert await rl.retry_after("k") == 0 and await rl.retry_after("k") == 0
    wait = await rl.retry_after("k")
    assert 59 < wait <= 60
    assert await rl.retry_after("other") == 0  # per key
    clock.t += 30
    assert 29 < await rl.retry_after("k") <= 30
    clock.t += 30
    assert await rl.retry_after("k") == 0
    assert await st.rate_limiter(0).retry_after("k") == 0  # 0 = no limit


async def test_cache_roundtrip(state):
    st, _ = state
    c = st.cache(ttl_s=60, max_entries=10)
    key = c.key("m", [{"role": "user", "content": "hi"}], {})
    assert await c.get(key) is None and await c.get(None) is None
    await c.put(key, UpstreamResult(body={"choices": [1]}, prompt_tokens=3, completion_tokens=4))
    hit = await c.get(key)
    assert hit.body == {"choices": [1]} and (hit.prompt_tokens, hit.completion_tokens) == (3, 4)



async def test_cache_stale_entries_only_on_request(state):
    st, clock = state
    c = st.cache(ttl_s=60, max_entries=10, stale_s=600)
    key = c.key("m", [{"role": "user", "content": "hi"}], {})
    await c.put(key, UpstreamResult(body={"choices": [1]}, prompt_tokens=3, completion_tokens=4))
    clock.t += 120  # past the TTL
    assert await c.get(key) is None  # not served as a normal hit
    assert (await c.get_stale(key)).body == {"choices": [1]}
    clock.t += 600  # past TTL + stale window
    assert await c.get_stale(key) is None


# ---------- Redis: shared by replicas ----------


async def test_replicas_share_rate_limit(redis_replicas):
    a, b = redis_replicas(), redis_replicas()
    ra, rb = a.rate_limiter(3), b.rate_limiter(3)
    assert [await ra.retry_after("k"), await rb.retry_after("k"), await ra.retry_after("k")] == [0, 0, 0]
    assert await rb.retry_after("k") > 0 and await ra.retry_after("k") > 0


async def test_replicas_share_breaker_and_single_probe(redis_replicas):
    clock = Clock()
    a, b = redis_replicas(clock), redis_replicas(clock)
    ba, bb = a.breaker("groq", 2, 10), b.breaker("groq", 2, 10)
    await ba.record_failure()
    await bb.record_failure()  # two failures seen by two replicas open the breaker for both
    assert not await ba.allow() and not await bb.allow()
    clock.t += 10
    assert await ba.allow()  # replica A probes...
    assert not await bb.allow()  # ...so replica B doesn't
    await ba.record_success()
    assert await bb.state() is State.CLOSED


async def test_replicas_share_quota_and_cache(redis_replicas):
    a, b = redis_replicas(), redis_replicas()
    qa, qb = a.quota("gemini", 2, None, None), b.quota("gemini", 2, None, None)
    assert await qa.acquire(10) and await qb.acquire(10)
    assert not await qa.acquire(1) and not await qb.acquire(1)
    await qa.cooldown(30)  # a 429 seen by one replica cools the provider down for all
    assert (await qb.snapshot())["cooldown_s"] == 30
    ca, cb = a.cache(60, 10), b.cache(60, 10)
    await ca.put("k", UpstreamResult(body={"x": 1}, prompt_tokens=1, completion_tokens=1))
    assert (await cb.get("k")).body == {"x": 1}


async def test_probe_slot_expires_if_its_replica_dies(redis_replicas, monkeypatch):
    monkeypatch.setattr(state_mod, "PROBE_LEASE_S", 0.05)
    clock = Clock()
    a, b = redis_replicas(clock), redis_replicas(clock)
    await a.breaker("p", 1, 10).record_failure()
    clock.t += 10
    assert await a.breaker("p", 1, 10).allow()  # A takes the probe, then crashes without reporting back
    assert not await b.breaker("p", 1, 10).allow()
    await asyncio.sleep(0.1)
    assert await b.breaker("p", 1, 10).allow()  # the lease ran out, so B can probe


async def test_unreachable_redis_falls_back_to_local_state():
    st = RedisState("redis://127.0.0.1:1/0", prefix="t:")  # nothing listens on port 1
    before = metrics.STATE_FALLBACKS._value.get()
    rl = st.rate_limiter(1)
    assert await rl.retry_after("k") == 0
    assert await rl.retry_after("k") > 0  # still limited, by the in-process twin
    assert st.degraded
    assert metrics.STATE_FALLBACKS._value.get() == before + 1  # one failed call, then local until the retry
    assert (await st.status())["redis_ok"] is False
    await st.close()


def test_make_state_reads_redis_url(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    assert isinstance(make_state(), LocalState)
    monkeypatch.setenv("REDIS_URL", "  ")
    assert isinstance(make_state(), LocalState)
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    assert isinstance(make_state(), RedisState)


# ---------- end to end: two gateway apps, one Redis ----------

KEY = "test-key-0123456789abcdef"


def two_gateways(monkeypatch, tmp_path, redis_replicas, rpm=0):
    monkeypatch.setenv("GROQ_API_KEY", "test")
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setenv("GATEWAY_DB", str(tmp_path / "req.db"))
    fake = FakeUpstreams()
    apps = []
    for _ in range(2):
        settings = load_settings(ROOT / "config/providers.yaml")
        settings.reliability["backoff_base_s"] = 0
        settings.reliability["breaker"]["failure_threshold"] = 3
        apps.append(create_app(settings, transport=httpx.MockTransport(fake.handler),
                               auth=AuthConfig(keys=[KEY], rate_limit_rpm=rpm), state=redis_replicas()))
    return apps, fake


def test_two_gateways_share_the_per_key_limit(monkeypatch, tmp_path, redis_replicas):
    (a, b), _ = two_gateways(monkeypatch, tmp_path, redis_replicas, rpm=2)
    h = {"authorization": f"Bearer {KEY}"}
    with TestClient(a) as ca, TestClient(b) as cb:
        codes = [ask(ca, "1", model="fast", headers=h).status_code, ask(cb, "2", model="fast", headers=h).status_code,
                 ask(cb, "3", model="fast", headers=h).status_code, ask(ca, "4", model="fast", headers=h).status_code]
    assert codes == [200, 200, 429, 429]


def test_breaker_opened_by_one_gateway_protects_the_other(monkeypatch, tmp_path, redis_replicas):
    (a, b), fake = two_gateways(monkeypatch, tmp_path, redis_replicas)
    h = {"authorization": f"Bearer {KEY}"}
    fake.set("generativelanguage.googleapis.com", lambda body: httpx.Response(500, text="down"))
    with TestClient(a) as ca, TestClient(b) as cb:
        r = ask(ca, "x", model="strong", headers=h)  # 3 failed tries on gemini open its breaker
        assert r.status_code == 200 and r.json()["x_gateway"]["served_model"] != "strong"
        assert cb.get("/admin/status", headers=h).json()["providers"]["gemini"]["breaker"] == "open"
        fake.calls.clear()
        assert ask(cb, "y", model="strong", headers=h).status_code == 200
        assert not [c for c in fake.calls if c[0] == "generativelanguage.googleapis.com"]  # B never tried it
        assert cb.get("/admin/status", headers=h).json()["state"]["backend"] == "redis"


def test_cached_answer_is_served_by_the_other_gateway(monkeypatch, tmp_path, redis_replicas):
    (a, b), fake = two_gateways(monkeypatch, tmp_path, redis_replicas)
    h = {"authorization": f"Bearer {KEY}"}
    with TestClient(a) as ca, TestClient(b) as cb:
        assert ask(ca, "same", model="fast", temperature=0, headers=h).json()["x_gateway"]["cache_hit"] is False
        assert ask(cb, "same", model="fast", temperature=0, headers=h).json()["x_gateway"]["cache_hit"] is True
    assert len(fake.calls) == 1


async def test_concurrent_acquires_never_overshoot(redis_replicas):
    """Check-and-count is one step: 20 concurrent requests from two replicas against rpm=5 get exactly 5."""
    a, b = redis_replicas(), redis_replicas()
    qa, qb = a.quota("p", 5, None, None), b.quota("p", 5, None, None)
    results = await asyncio.gather(*[(qa if i % 2 else qb).acquire(1) for i in range(20)])
    assert sum(results) == 5


async def test_low_priority_share_of_quota(state):
    st, _ = state
    q = st.quota("p", rpm=None, rpd=4, tpm=None, tpd=None)
    assert await q.acquire(1, share=0.5) and await q.acquire(1, share=0.5)
    assert not await q.acquire(1, share=0.5)  # low priority gets half of the 4
    assert await q.acquire(1) and await q.acquire(1)  # the reserved half is still there for everyone else
    assert not await q.acquire(1)
