"""API keys and per-key rate limits, for running the gateway where strangers can reach it.

    GATEWAY_API_KEYS        comma-separated keys clients must send, as "Authorization: Bearer <key>"
                            or "x-api-key: <key>". Empty means no auth (fine on your own laptop).
    GATEWAY_REQUIRE_AUTH    "true" makes the gateway refuse to start without keys, so a public
                            deploy can't come up open by mistake. The production compose file sets it.
    GATEWAY_RATE_LIMIT_RPM  requests per minute per key (0 = no limit). Protects the free-tier quotas
                            behind the gateway from one leaked or runaway key.

/v1/* and /admin/* need a key. /health, /metrics and the UI's static files don't: the UI asks for the
key itself, and /metrics is for Prometheus on the private network (the production proxy blocks it).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
from collections import deque
from dataclasses import dataclass, field

PROTECTED_PREFIXES = ("/v1/", "/admin/")


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "on")


@dataclass
class AuthConfig:
    keys: list[str] = field(default_factory=list)
    rate_limit_rpm: int = 0
    require: bool = False

    @classmethod
    def from_env(cls) -> AuthConfig:
        keys = [k.strip() for k in os.environ.get("GATEWAY_API_KEYS", "").split(",") if k.strip()]
        rpm = int(os.environ.get("GATEWAY_RATE_LIMIT_RPM", "0") or 0)
        return cls(keys=keys, rate_limit_rpm=rpm, require=_truthy(os.environ.get("GATEWAY_REQUIRE_AUTH")))

    def validate(self) -> None:
        if self.require and not self.keys:
            raise RuntimeError("GATEWAY_REQUIRE_AUTH is set but GATEWAY_API_KEYS is empty; refusing to start open")
        weak = [k for k in self.keys if len(k) < 16]
        if self.require and weak:
            raise RuntimeError("every key in GATEWAY_API_KEYS must be at least 16 characters")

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
    def __init__(self, cfg: AuthConfig, clock=time.monotonic):
        self.cfg = cfg
        self.clock = clock
        self._hits: dict[str, deque] = {}

    def check_key(self, presented: str | None) -> str | None:
        """The key's id if it's valid, else None. Compares every key in constant time."""
        if presented is None:
            return None
        ok = None
        for k in self.cfg.keys:
            if hmac.compare_digest(presented.encode(), k.encode()):
                ok = key_id(k)
        return ok

    def retry_after(self, kid: str) -> float:
        """0 if this key may make a request now (and counts it), else seconds until it may."""
        if self.cfg.rate_limit_rpm <= 0:
            return 0.0
        now = self.clock()
        hits = self._hits.setdefault(kid, deque())
        while hits and now - hits[0] >= 60:
            hits.popleft()
        if len(hits) >= self.cfg.rate_limit_rpm:
            return max(0.1, 60 - (now - hits[0]))
        hits.append(now)
        return 0.0
