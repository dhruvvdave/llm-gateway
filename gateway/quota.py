"""Quota-aware routing: track each provider's free-tier limits and refuse before the provider 429s us.

Sliding windows of 60s (rpm, tpm) and 24h (rpd), kept in memory. A provider that returns 429 anyway
is put on cooldown for its Retry-After.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

MINUTE = 60.0
DAY = 86_400.0


@dataclass
class QuotaTracker:
    rpm: int | None = None
    rpd: int | None = None
    tpm: int | None = None
    clock: callable = field(default=time.time, repr=False)

    _minute: deque = field(default_factory=deque)  # (ts, tokens)
    _day: deque = field(default_factory=deque)  # ts
    _extra: deque = field(default_factory=deque)  # (ts, tokens) corrections from streamed requests
    cooldown_until: float = 0.0

    def _trim(self, now: float) -> None:
        while self._minute and now - self._minute[0][0] >= MINUTE:
            self._minute.popleft()
        while self._day and now - self._day[0] >= DAY:
            self._day.popleft()
        while self._extra and now - self._extra[0][0] >= MINUTE:
            self._extra.popleft()

    def _tokens(self) -> int:
        return sum(t for _, t in self._minute) + sum(t for _, t in self._extra)

    def has_room(self, tokens: int) -> bool:
        now = self.clock()
        if now < self.cooldown_until:
            return False
        self._trim(now)
        if self.rpm is not None and len(self._minute) >= self.rpm:
            return False
        if self.rpd is not None and len(self._day) >= self.rpd:
            return False
        if self.tpm is not None and self._tokens() + tokens > self.tpm:
            return False
        return True

    def record(self, tokens: int) -> None:
        now = self.clock()
        self._minute.append((now, tokens))
        self._day.append(now)

    def add_tokens(self, tokens: int) -> None:
        """Correct the token count once a streamed request reports its real usage (no extra request)."""
        if tokens > 0:
            self._extra.append((self.clock(), tokens))

    def cooldown(self, seconds: float) -> None:
        self.cooldown_until = max(self.cooldown_until, self.clock() + seconds)

    def snapshot(self) -> dict:
        now = self.clock()
        self._trim(now)
        return {
            "rpm_used": len(self._minute),
            "rpm_limit": self.rpm,
            "rpd_used": len(self._day),
            "rpd_limit": self.rpd,
            "tpm_used": self._tokens(),
            "tpm_limit": self.tpm,
            "cooldown_s": max(0.0, round(self.cooldown_until - now, 1)),
        }
