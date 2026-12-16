"""API keys and per-key rate limits, for running the gateway where strangers can reach it.

    GATEWAY_API_KEYS        comma-separated keys clients must send, as "Authorization: Bearer <key>"
                            or "x-api-key: <key>". Empty means no auth (fine on your own laptop).
    GATEWAY_REQUIRE_AUTH    "true" makes the gateway refuse to start without keys, so a public
                            deploy can't come up open by mistake. The production compose file sets it.
    GATEWAY_RATE_LIMIT_RPM  requests per minute per key (0 = no limit). Protects the free-tier quotas
                            behind the gateway from one leaked or runaway key. The count lives in
                            gateway/state.py, so with REDIS_URL set it is shared by every replica.
    GATEWAY_KEY_DAILY_BUDGET_USD
                            shadow dollars each key may spend per UTC day (empty or 0 = no budget). A
                            key over budget gets 429 until 00:00 UTC. Without keys, every client shares
                            one budget. Checked before a request and charged after it, so the last
                            request of the day can overshoot by its own cost.
    GATEWAY_KEY_BUDGET_DOWNGRADE_AT
                            fraction of the budget (e.g. 0.8) after which a key's model="auto" requests
                            go to routing.budget_model (the cheapest tier) instead of the usual policy,
                            so the budget stretches over more requests before it runs out. Empty = off.

/v1/* and /admin/* need a key. /health, /metrics and the UI's static files don't: the UI asks for the
key itself, and /metrics is for Prometheus on the private network (the production proxy blocks it).
"""

from __future__ import annotations

import hashlib
import hmac
import os
from dataclasses import dataclass, field

PROTECTED_PREFIXES = ("/v1/", "/admin/")


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class AuthConfig:
    keys: list[str] = field(default_factory=list)
    rate_limit_rpm: int = 0
    require: bool = False
    daily_budget_usd: float = 0.0
    downgrade_at: float | None = None  # fraction of the daily budget

    @classmethod
    def from_env(cls) -> AuthConfig:
        keys = [k.strip() for k in os.environ.get("GATEWAY_API_KEYS", "").split(",") if k.strip()]
        rpm = int(os.environ.get("GATEWAY_RATE_LIMIT_RPM", "0") or 0)
        budget = float(os.environ.get("GATEWAY_KEY_DAILY_BUDGET_USD", "0") or 0)
        downgrade = os.environ.get("GATEWAY_KEY_BUDGET_DOWNGRADE_AT", "").strip()
        return cls(keys=keys, rate_limit_rpm=rpm, require=_truthy(os.environ.get("GATEWAY_REQUIRE_AUTH")),
                   daily_budget_usd=budget, downgrade_at=float(downgrade) if downgrade else None)

    def validate(self) -> None:
        if self.require and not self.keys:
            raise RuntimeError("GATEWAY_REQUIRE_AUTH is set but GATEWAY_API_KEYS is empty; refusing to start open")
        weak = [k for k in self.keys if len(k) < 16]
        if self.require and weak:
            raise RuntimeError("every key in GATEWAY_API_KEYS must be at least 16 characters")
        if self.daily_budget_usd < 0:
            raise RuntimeError("GATEWAY_KEY_DAILY_BUDGET_USD must be 0 (off) or more")
        if self.downgrade_at is not None and not 0 < self.downgrade_at < 1:
            raise RuntimeError("GATEWAY_KEY_BUDGET_DOWNGRADE_AT must be a fraction between 0 and 1")

    @property
    def enabled(self) -> bool:
        return bool(self.keys)


def key_from_headers(authorization: str | None, x_api_key: str | None) -> str | None:
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip() or None
    return (x_api_key or "").strip() or None


def key_id(key: str) -> str:
    """A short, non-reversible label for a key, safe to log."""
    return "key-" + hashlib.sha256(key.encode()).hexdigest()[:8]


class Authenticator:
    def __init__(self, cfg: AuthConfig, limiter=None):
        """limiter: a rate limiter from gateway/state.py; defaults to one kept in this process."""
        from .state import LocalRateLimiter

        self.cfg = cfg
        self.limiter = limiter or LocalRateLimiter(cfg.rate_limit_rpm)

    def check_key(self, presented: str | None) -> str | None:
        """The key's id if it's valid, else None. Compares every key in constant time."""
        if presented is None:
            return None
        ok = None
        for k in self.cfg.keys:
            if hmac.compare_digest(presented.encode(), k.encode()):
                ok = key_id(k)
        return ok

    async def retry_after(self, kid: str) -> float:
        """0 if this key may make a request now (and counts it), else seconds until it may."""
        return await self.limiter.retry_after(kid)
