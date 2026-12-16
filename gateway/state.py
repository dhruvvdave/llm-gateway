"""Shared state: per-key rate limits and spend, provider quotas, circuit breakers and the response cache.

With REDIS_URL unset, all of it lives in this process (fine for one gateway process). With REDIS_URL set,
it lives in Redis, so every replica or worker process sees the same counts:

    - a client's 20 requests/minute are 20 across all replicas, not 20 per replica;
    - so is a key's daily spend budget;
    - a free tier's 30 rpm is shared, so N replicas don't send N x 30 and collect 429s;
    - one replica seeing a provider fail opens the breaker for all of them;
    - a cached answer is served by whichever replica gets the repeat request;
    - quota counts survive a gateway restart (the daily window matters for free tiers).

Each check is one round trip and runs as a Lua script, so check-and-count is atomic across replicas.
Times are wall-clock seconds from the gateway (time.time); replicas on one host share a clock, and
NTP keeps separate hosts within milliseconds, far below the 1-60 s windows used here.

If Redis stops answering, the gateway keeps serving with in-process state (each replica on its own,
as before) and tries Redis again a few seconds later. Requests never fail because Redis is down.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections import deque
from typing import Any

from . import metrics
from .breaker import CircuitBreaker, State
from .cache import ResponseCache
from .providers import UpstreamResult
from .quota import MINUTE, QuotaTracker, scaled

log = logging.getLogger("gateway.state")

DAY_S = 86_400
RETRY_REDIS_AFTER_S = 5.0  # after a Redis error, use local state this long before trying Redis again
PROBE_LEASE_S = 60.0  # a half-open probe slot frees itself after this, even if its replica died mid-call


# ---------------------------------------------------------------- in-process ----------


class LocalBreaker:
    def __init__(self, failure_threshold: int, reset_after_s: float, clock=time.monotonic):
        self.core = CircuitBreaker(failure_threshold=failure_threshold, reset_after_s=reset_after_s, clock=clock)

    async def state(self) -> State:
        return self.core.state

    async def allow(self) -> bool:
        return self.core.allow()

    async def record_success(self) -> None:
        self.core.record_success()

    async def release(self) -> None:
        self.core.release()

    async def record_failure(self) -> State:
        self.core.record_failure()
        return self.core.state


class LocalQuota:
    def __init__(self, rpm: int | None, rpd: int | None, tpm: int | None, clock=time.time, tpd: int | None = None):
        self.core = QuotaTracker(rpm=rpm, rpd=rpd, tpm=tpm, tpd=tpd, clock=clock)

    async def acquire(self, tokens: int, share: float = 1.0) -> bool:
        return self.core.acquire(tokens, share)

    async def add_tokens(self, tokens: int) -> None:
        self.core.add_tokens(tokens)

    async def cooldown(self, seconds: float) -> None:
        self.core.cooldown(seconds)

    async def snapshot(self) -> dict:
        return self.core.snapshot()


class LocalRateLimiter:
    """Sliding 60 s window per key."""

    def __init__(self, rpm: int, clock=time.monotonic):
        self.rpm = rpm
        self.clock = clock
        self._hits: dict[str, deque] = {}

    async def retry_after(self, kid: str) -> float:
        """0 if this key may make a request now (and counts it), else seconds until it may."""
        if self.rpm <= 0:
            return 0.0
        now = self.clock()
        hits = self._hits.setdefault(kid, deque())
        while hits and now - hits[0] >= MINUTE:
            hits.popleft()
        if len(hits) >= self.rpm:
            return max(0.1, MINUTE - (now - hits[0]))
        hits.append(now)
        return 0.0


def utc_day(now: float) -> int:
    """Days since the epoch, UTC: spend budgets reset at 00:00 UTC."""
    return int(now // DAY_S)


class LocalSpend:
    """Shadow dollars spent per key per UTC day."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self._spent: dict[tuple[str, int], float] = {}

    async def spent(self, kid: str) -> float:
        return self._spent.get((kid, utc_day(self.clock())), 0.0)

    async def add(self, kid: str, usd: float) -> None:
        if usd <= 0:
            return
        day = utc_day(self.clock())
        for k in [k for k in self._spent if k[1] < day]:  # forget past days
            del self._spent[k]
        self._spent[(kid, day)] = self._spent.get((kid, day), 0.0) + usd

    def seconds_to_reset(self) -> float:
        now = self.clock()
        return (utc_day(now) + 1) * DAY_S - now


class LocalCache:
    def __init__(self, ttl_s: float, max_entries: int, stale_s: float = 0, clock=time.monotonic):
        self.core = ResponseCache(ttl_s, max_entries, clock=clock, stale_s=stale_s)

    key = staticmethod(ResponseCache.key)

    async def get(self, key: str | None) -> UpstreamResult | None:
        return self.core.get(key)

    async def get_stale(self, key: str | None) -> UpstreamResult | None:
        return self.core.get(key, stale=True)

    async def put(self, key: str | None, value: UpstreamResult) -> None:
        self.core.put(key, value)


class LocalState:
    backend = "memory"

    def __init__(self, clock=None):
        self.clock = clock  # tests pass a fake clock; None means each part's usual clock

    def breaker(self, name: str, failure_threshold: int, reset_after_s: float) -> LocalBreaker:
        return LocalBreaker(failure_threshold, reset_after_s, clock=self.clock or time.monotonic)

    def quota(self, name: str, rpm: int | None, rpd: int | None, tpm: int | None,
              tpd: int | None = None) -> LocalQuota:
        return LocalQuota(rpm, rpd, tpm, clock=self.clock or time.time, tpd=tpd)

    def rate_limiter(self, rpm: int) -> LocalRateLimiter:
        return LocalRateLimiter(rpm, clock=self.clock or time.monotonic)

    def cache(self, ttl_s: float, max_entries: int, stale_s: float = 0) -> LocalCache:
        return LocalCache(ttl_s, max_entries, stale_s, clock=self.clock or time.monotonic)

    def spend(self) -> LocalSpend:
        return LocalSpend(clock=self.clock or time.time)

    async def status(self) -> dict:
        return {"backend": self.backend}

    async def close(self) -> None:
        pass


# ---------------------------------------------------------------- Redis ----------
# Lua numbers become Redis integers on return, so scripts return fractional values as strings.

# Returns 2 if the breaker has no record at all (healthy, nothing to reset), 1 if allowed, 0 if not.
_BREAKER_ALLOW = """
if redis.call('EXISTS', KEYS[1]) == 0 then return 2 end
local opened = redis.call('HGET', KEYS[1], 'opened_at')
if not opened then return 1 end
if tonumber(ARGV[1]) - tonumber(opened) < tonumber(ARGV[2]) then return 0 end
if redis.call('SET', KEYS[2], '1', 'NX', 'PX', ARGV[3]) then return 1 end
return 0
"""

# Returns the state after the failure: 0 closed, 1 open.
_BREAKER_FAILURE = """
local now = tonumber(ARGV[1])
redis.call('DEL', KEYS[2])
local opened = redis.call('HGET', KEYS[1], 'opened_at')
if opened and now - tonumber(opened) >= tonumber(ARGV[2]) then
  redis.call('HSET', KEYS[1], 'opened_at', ARGV[1])
  return 1
end
local failures = redis.call('HINCRBY', KEYS[1], 'failures', 1)
if failures >= tonumber(ARGV[3]) then
  redis.call('HSET', KEYS[1], 'opened_at', ARGV[1])
  return 1
end
if opened then return 1 end
return 0
"""

# KEYS: minute zset, day zset, cooldown, token corrections zset; then, only when a daily token limit is set,
# day token buckets (hash: minute number -> tokens), the bucket index (zset scored by each bucket's end) and
# the running day total. Minute members are "<id>:<tokens>", corrections "<id>:<+/-tokens>". Day tokens are
# kept per minute with a running total, so a check costs the same with 10 or 10,000 requests in the day;
# a bucket leaves the window when its whole minute is more than 24 h old (up to a minute late, so the count
# errs high). The usage part is shared by the read-only and the acquiring script.
_QUOTA_USAGE_LUA = """
local now = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - 60)
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now - 86400)
redis.call('ZREMRANGEBYSCORE', KEYS[4], '-inf', now - 60)
local tokens = 0
for _, m in ipairs(redis.call('ZRANGE', KEYS[1], 0, -1)) do tokens = tokens + tonumber(string.match(m, ':(-?%d+)$')) end
for _, m in ipairs(redis.call('ZRANGE', KEYS[4], 0, -1)) do tokens = tokens + tonumber(string.match(m, ':(-?%d+)$')) end
local rpm_used = redis.call('ZCARD', KEYS[1])
local rpd_used = redis.call('ZCARD', KEYS[2])
local cool = redis.call('GET', KEYS[3]) or '0'
local day_tokens = 0
if KEYS[5] then
  local old = redis.call('ZRANGEBYSCORE', KEYS[6], '-inf', now - 86400)
  if #old > 0 then
    local gone = 0
    for _, v in ipairs(redis.call('HMGET', KEYS[5], unpack(old))) do gone = gone + tonumber(v or '0') end
    redis.call('HDEL', KEYS[5], unpack(old))
    redis.call('ZREM', KEYS[6], unpack(old))
    redis.call('DECRBY', KEYS[7], gone)
  end
  day_tokens = tonumber(redis.call('GET', KEYS[7]) or '0')
end
"""

_QUOTA_USAGE = _QUOTA_USAGE_LUA + "return {rpm_used, rpd_used, tokens, cool, day_tokens}"

# Adds ARGV[3] tokens to the current minute's day bucket. Needs the day keys as KEYS[5..7].
_DAY_ADD_LUA = """
local function day_add(n)
  local b = math.floor(now / 60)
  redis.call('HINCRBY', KEYS[5], b, n)
  redis.call('ZADD', KEYS[6], (b + 1) * 60, b)
  redis.call('INCRBY', KEYS[7], n)
  for i = 5, 7 do redis.call('PEXPIRE', KEYS[i], 86461000) end
end
"""

# ARGV: now, id, tokens, rpm, rpd, tpm, tpd (-1 = no limit). Returns 1 and counts the request, or 0.
_QUOTA_ACQUIRE = _QUOTA_USAGE_LUA + _DAY_ADD_LUA + """
if now < tonumber(cool) then return 0 end
local rpm, rpd, tpm, tpd = tonumber(ARGV[4]), tonumber(ARGV[5]), tonumber(ARGV[6]), tonumber(ARGV[7])
local want = tonumber(ARGV[3])
if rpm >= 0 and rpm_used >= rpm then return 0 end
if rpd >= 0 and rpd_used >= rpd then return 0 end
if tpm >= 0 and tokens + want > tpm then return 0 end
if tpd >= 0 and day_tokens + want > tpd then return 0 end
redis.call('ZADD', KEYS[1], now, ARGV[2] .. ':' .. ARGV[3])
redis.call('ZADD', KEYS[2], now, ARGV[2])
redis.call('PEXPIRE', KEYS[1], 61000)
redis.call('PEXPIRE', KEYS[2], 86401000)
if KEYS[5] then day_add(want) end
return 1
"""

# KEYS: as for the usage script. ARGV: now, id, tokens (+/-).
_QUOTA_ADD_TOKENS = "local now = tonumber(ARGV[1])\n" + _DAY_ADD_LUA + """
redis.call('ZADD', KEYS[4], ARGV[1], ARGV[2] .. ':' .. ARGV[3])
redis.call('PEXPIRE', KEYS[4], 61000)
if KEYS[5] then day_add(tonumber(ARGV[3])) end
return 1
"""

_QUOTA_COOLDOWN = """
local cur = tonumber(redis.call('GET', KEYS[1]) or '0')
if tonumber(ARGV[1]) > cur then
  redis.call('SET', KEYS[1], ARGV[1], 'PX', ARGV[2])
end
return 1
"""

_RATE_LIMIT = """
local now = tonumber(ARGV[1])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - 60)
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  return tostring(math.max(0.1, 60 - (now - tonumber(oldest[2]))))
end
redis.call('ZADD', KEYS[1], now, ARGV[3])
redis.call('PEXPIRE', KEYS[1], 61000)
return '0'
"""


class RedisState:
    """State in Redis, with a LocalState twin used while Redis is unreachable."""

    backend = "redis"

    def __init__(self, url: str, prefix: str = "gw:", clock=time.time, client: Any = None):
        import redis.asyncio as aioredis  # imported here so the in-memory mode doesn't need the package

        self.redis = client or aioredis.from_url(
            url, decode_responses=True, socket_timeout=0.5, socket_connect_timeout=0.5, health_check_interval=30,
        )
        self.url = url
        self.prefix = prefix
        self.clock = clock
        self.local = LocalState(clock if clock is not time.time else None)
        self._down_until = 0.0
        self._errors = (aioredis.RedisError, OSError, asyncio.TimeoutError)
        s = self.redis.register_script
        self.breaker_allow = s(_BREAKER_ALLOW)
        self.breaker_failure = s(_BREAKER_FAILURE)
        self.quota_usage = s(_QUOTA_USAGE)
        self.quota_acquire = s(_QUOTA_ACQUIRE)
        self.quota_add_tokens = s(_QUOTA_ADD_TOKENS)
        self.quota_cooldown = s(_QUOTA_COOLDOWN)
        self.rate_limit = s(_RATE_LIMIT)

    def k(self, *parts: str) -> str:
        return self.prefix + ":".join(parts)

    @property
    def degraded(self) -> bool:
        return time.monotonic() < self._down_until

    async def run(self, redis_call, local_call):
        """Run a Redis operation; on any Redis failure, run the local one and stay local for a few seconds."""
        if self.degraded:
            return await local_call()
        try:
            return await redis_call()
        except self._errors as e:
            if not self.degraded:
                log.warning("redis unavailable (%s: %s); using in-process state for %.0fs",
                            type(e).__name__, e, RETRY_REDIS_AFTER_S)
            self._down_until = time.monotonic() + RETRY_REDIS_AFTER_S
            metrics.STATE_FALLBACKS.inc()
            return await local_call()

    def breaker(self, name: str, failure_threshold: int, reset_after_s: float) -> RedisBreaker:
        return RedisBreaker(self, name, failure_threshold, reset_after_s)

    def quota(self, name: str, rpm: int | None, rpd: int | None, tpm: int | None,
              tpd: int | None = None) -> RedisQuota:
        return RedisQuota(self, name, rpm, rpd, tpm, tpd)

    def rate_limiter(self, rpm: int) -> RedisRateLimiter:
        return RedisRateLimiter(self, rpm)

    def cache(self, ttl_s: float, max_entries: int, stale_s: float = 0) -> RedisCache:
        return RedisCache(self, ttl_s, max_entries, stale_s)

    def spend(self) -> RedisSpend:
        return RedisSpend(self)

    async def status(self) -> dict:
        try:
            await self.redis.ping()
            ok = True
        except self._errors:
            ok = False
        return {"backend": self.backend, "redis_ok": ok, "degraded": self.degraded}

    async def close(self) -> None:
        try:
            await self.redis.aclose()
        except self._errors:
            pass


class RedisBreaker:
    def __init__(self, st: RedisState, name: str, failure_threshold: int, reset_after_s: float):
        self.st = st
        self.threshold = failure_threshold
        self.reset_after_s = reset_after_s
        self.keys = [st.k("breaker", name), st.k("breaker", name, "probe")]
        self.local = st.local.breaker(name, failure_threshold, reset_after_s)
        # Whether a success may have something to reset. While the provider is healthy there's no record
        # in Redis, and record_success skips its round trip.
        self._dirty = True

    async def state(self) -> State:
        async def remote():
            opened = await self.st.redis.hget(self.keys[0], "opened_at")
            if opened is None:
                return State.CLOSED
            return State.HALF_OPEN if self.st.clock() - float(opened) >= self.reset_after_s else State.OPEN

        return await self.st.run(remote, self.local.state)

    async def allow(self) -> bool:
        async def remote():
            args = [repr(self.st.clock()), self.reset_after_s, int(PROBE_LEASE_S * 1000)]
            verdict = await self.st.breaker_allow(keys=self.keys, args=args)
            if verdict != 2:
                self._dirty = True
            return bool(verdict)

        return await self.st.run(remote, self.local.allow)

    async def record_success(self) -> None:
        async def remote():
            if self._dirty:
                self._dirty = False
                await self.st.redis.delete(*self.keys)

        await self.st.run(remote, self.local.record_success)

    async def release(self) -> None:
        async def remote():
            await self.st.redis.delete(self.keys[1])

        await self.st.run(remote, self.local.release)

    async def record_failure(self) -> State:
        self._dirty = True

        async def remote():
            args = [repr(self.st.clock()), self.reset_after_s, self.threshold]
            return State.OPEN if await self.st.breaker_failure(keys=self.keys, args=args) else State.CLOSED

        return await self.st.run(remote, self.local.record_failure)


class RedisQuota:
    def __init__(self, st: RedisState, name: str, rpm: int | None, rpd: int | None, tpm: int | None,
                 tpd: int | None = None):
        self.st = st
        self.rpm, self.rpd, self.tpm, self.tpd = rpm, rpd, tpm, tpd
        self.limited = any(v is not None for v in (rpm, rpd, tpm, tpd))
        self.keys = [st.k("quota", name, "minute"), st.k("quota", name, "day"), st.k("quota", name, "cooldown"),
                     st.k("quota", name, "adjust")]
        if tpd is not None:  # day token buckets, kept only for a provider with a daily token limit
            self.keys += [st.k("quota", name, "day_tokens"), st.k("quota", name, "day_index"),
                          st.k("quota", name, "day_total")]
        self.local = st.local.quota(name, rpm, rpd, tpm, tpd)

    async def acquire(self, tokens: int, share: float = 1.0) -> bool:
        async def remote():
            if not self.limited:
                # Nothing to count against; only a 429 cooldown can say no. One GET, nothing stored.
                cool = await self.st.redis.get(self.keys[2])
                return cool is None or self.st.clock() >= float(cool)
            limits = [-1 if v is None else scaled(v, share) for v in (self.rpm, self.rpd, self.tpm, self.tpd)]
            args = [repr(self.st.clock()), uuid.uuid4().hex, int(tokens), *limits]
            return bool(await self.st.quota_acquire(keys=self.keys, args=args))

        return await self.st.run(remote, lambda: self.local.acquire(tokens, share))

    async def add_tokens(self, tokens: int) -> None:
        if not tokens or not self.limited:
            return

        async def remote():
            args = [repr(self.st.clock()), uuid.uuid4().hex, int(tokens)]
            await self.st.quota_add_tokens(keys=self.keys, args=args)

        await self.st.run(remote, lambda: self.local.add_tokens(tokens))

    async def cooldown(self, seconds: float) -> None:
        async def remote():
            until = self.st.clock() + seconds
            await self.st.quota_cooldown(keys=self.keys[2:3], args=[repr(until), int(seconds * 1000) + 1000])

        await self.st.run(remote, lambda: self.local.cooldown(seconds))

    async def snapshot(self) -> dict:
        """Usage counts are kept only for providers with limits; the others show 0."""
        async def remote():
            rpm_used, rpd_used, tpm_used, cool, tpd_used = await self.st.quota_usage(
                keys=self.keys, args=[repr(self.st.clock())])
            return {
                "rpm_used": int(rpm_used), "rpm_limit": self.rpm, "rpd_used": int(rpd_used), "rpd_limit": self.rpd,
                "tpm_used": int(tpm_used), "tpm_limit": self.tpm, "tpd_used": int(tpd_used), "tpd_limit": self.tpd,
                "cooldown_s": max(0.0, round(float(cool) - self.st.clock(), 1)),
            }

        return await self.st.run(remote, self.local.snapshot)


class RedisRateLimiter:
    def __init__(self, st: RedisState, rpm: int):
        self.st = st
        self.rpm = rpm
        self.local = st.local.rate_limiter(rpm)

    async def retry_after(self, kid: str) -> float:
        if self.rpm <= 0:
            return 0.0

        async def remote():
            args = [repr(self.st.clock()), self.rpm, uuid.uuid4().hex]
            return float(await self.st.rate_limit(keys=[self.st.k("ratelimit", kid)], args=args))

        return await self.st.run(remote, lambda: self.local.retry_after(kid))


class RedisCache:
    """Entries expire after ttl_s. Redis's maxmemory policy bounds the size instead of max_entries."""

    key = staticmethod(ResponseCache.key)

    def __init__(self, st: RedisState, ttl_s: float, max_entries: int, stale_s: float = 0):
        self.st = st
        self.ttl_s = ttl_s
        self.stale_s = stale_s
        self.local = st.local.cache(ttl_s, max_entries, stale_s)

    async def get(self, key: str | None, stale: bool = False) -> UpstreamResult | None:
        if key is None:
            return None

        async def remote():
            raw = await self.st.redis.get(self.st.k("cache", key))
            if raw is None:
                return None
            d = json.loads(raw)
            # Entries live ttl + stale_s in Redis; past ttl they're only for when nothing can answer.
            age = self.st.clock() - d["t"] if "t" in d else 0.0
            if age > self.ttl_s + self.stale_s or (age > self.ttl_s and not stale):
                return None
            return UpstreamResult(body=d["body"], prompt_tokens=d["prompt_tokens"], completion_tokens=d["completion_tokens"])

        local = (lambda: self.local.get_stale(key)) if stale else (lambda: self.local.get(key))
        return await self.st.run(remote, local)

    async def get_stale(self, key: str | None) -> UpstreamResult | None:
        return await self.get(key, stale=True)

    async def put(self, key: str | None, value: UpstreamResult) -> None:
        if key is None:
            return
        raw = json.dumps({"body": value.body, "prompt_tokens": value.prompt_tokens,
                          "completion_tokens": value.completion_tokens, "t": self.st.clock()}, separators=(",", ":"))

        async def remote():
            await self.st.redis.set(self.st.k("cache", key), raw, px=int((self.ttl_s + self.stale_s) * 1000))

        await self.st.run(remote, lambda: self.local.put(key, value))


class RedisSpend:
    """One float per key per UTC day (INCRBYFLOAT), kept two days."""

    def __init__(self, st: RedisState):
        self.st = st
        self.local = st.local.spend()

    def _key(self, kid: str) -> str:
        return self.st.k("spend", kid, str(utc_day(self.st.clock())))

    async def spent(self, kid: str) -> float:
        async def remote():
            return float(await self.st.redis.get(self._key(kid)) or 0.0)

        return await self.st.run(remote, lambda: self.local.spent(kid))

    async def add(self, kid: str, usd: float) -> None:
        if usd <= 0:
            return

        async def remote():
            key = self._key(kid)
            async with self.st.redis.pipeline(transaction=True) as p:
                p.incrbyfloat(key, usd)
                p.expire(key, 2 * DAY_S)
                await p.execute()

        await self.st.run(remote, lambda: self.local.add(kid, usd))

    def seconds_to_reset(self) -> float:
        now = self.st.clock()
        return (utc_day(now) + 1) * DAY_S - now


def make_state(url: str | None = None, prefix: str | None = None) -> LocalState | RedisState:
    """REDIS_URL set -> shared state in Redis; unset or empty -> in-process state."""
    url = os.environ.get("REDIS_URL", "") if url is None else url
    if not url.strip():
        return LocalState()
    return RedisState(url.strip(), prefix=prefix or os.environ.get("REDIS_PREFIX", "gw:"))
