"""Quota-aware routing: track each provider's free-tier limits and refuse before the provider 429s us.

Sliding windows of 60s (rpm, tpm) and 24h (rpd). A provider that returns 429 anyway is put on cooldown
for its Retry-After. A request is counted when it is sent (acquire), with its token estimate; once the
real usage is known, add_tokens corrects the minute's token count. This class keeps the counts in this
process; gateway/state.py has the same logic in Redis for several processes.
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
    _extra: deque = field(default_factory=deque)  # (ts, tokens) corrections once real usage is known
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

    def acquire(self, tokens: int) -> bool:
        """Check and count in one step, so concurrent requests can't all pass the same last slot."""
        if not self.has_room(tokens):
            return False
        self.record(tokens)
        return True

    def add_tokens(self, tokens: int) -> None:
        """Correct the minute's token count (negative if the estimate was too high); no extra request."""
        if tokens:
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
