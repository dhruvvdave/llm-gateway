"""Quota-aware routing: track each provider's free-tier limits and refuse before the provider 429s us.

Sliding windows of 60s (rpm, tpm) and 24h (rpd, tpd). A provider that returns 429 anyway is put on cooldown
for its Retry-After. A request is counted when it is sent (acquire), with its token estimate; once the
real usage is known, add_tokens corrects the minute's and the day's token counts. This class keeps the counts in this
process; gateway/state.py has the same logic in Redis for several processes.
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field

MINUTE = 60.0
DAY = 86_400.0


def scaled(limit: int | None, share: float) -> int | None:
    return None if limit is None else int(limit * share)


@dataclass
class QuotaTracker:
    rpm: int | None = None
    rpd: int | None = None
    tpm: int | None = None
    tpd: int | None = None  # tokens per day, e.g. Groq's 200K/day per model
    clock: callable = field(default=time.time, repr=False)

    _minute: deque = field(default_factory=deque)  # (ts, tokens)
    _day: deque = field(default_factory=deque)  # ts
    _extra: deque = field(default_factory=deque)  # (ts, tokens) corrections once real usage is known
    # Day tokens per minute, with a running total, so a check doesn't walk the whole day. A minute leaves
    # the window once all of it is more than 24 h old (up to a minute late: the count errs high).
    _day_buckets: dict = field(default_factory=dict)  # minute number -> tokens, oldest first
    _day_total: int = 0
    cooldown_until: float = 0.0

    def _trim(self, now: float) -> None:
        while self._minute and now - self._minute[0][0] >= MINUTE:
            self._minute.popleft()
        while self._day and now - self._day[0] >= DAY:
            self._day.popleft()
        while self._extra and now - self._extra[0][0] >= MINUTE:
            self._extra.popleft()
        while self._day_buckets:
            minute = next(iter(self._day_buckets))
            if (minute + 1) * MINUTE > now - DAY:
                break
            self._day_total -= self._day_buckets.pop(minute)

    def _tokens(self) -> int:
        return sum(t for _, t in self._minute) + sum(t for _, t in self._extra)

    def _day_add(self, now: float, tokens: int) -> None:
        if self.tpd is None:
            return
        minute = int(now // MINUTE)
        self._day_buckets[minute] = self._day_buckets.get(minute, 0) + tokens
        self._day_total += tokens

    def has_room(self, tokens: int, share: float = 1.0) -> bool:
        """share < 1 lets a low-priority request use only that part of each limit, leaving the rest free."""
        now = self.clock()
        if now < self.cooldown_until:
            return False
        self._trim(now)
        rpm, rpd, tpm, tpd = (scaled(v, share) for v in (self.rpm, self.rpd, self.tpm, self.tpd))
        if rpm is not None and len(self._minute) >= rpm:
            return False
        if rpd is not None and len(self._day) >= rpd:
            return False
        if tpm is not None and self._tokens() + tokens > tpm:
            return False
        if tpd is not None and self._day_total + tokens > tpd:
            return False
        return True

    def record(self, tokens: int) -> None:
        now = self.clock()
        self._minute.append((now, tokens))
        self._day.append(now)
        self._day_add(now, tokens)

    def acquire(self, tokens: int, share: float = 1.0) -> bool:
        """Check and count in one step, so concurrent requests can't all pass the same last slot."""
        if not self.has_room(tokens, share):
            return False
        self.record(tokens)
        return True

    def add_tokens(self, tokens: int) -> None:
        """Correct the token counts (negative if the estimate was too high); no extra request."""
        if tokens:
            now = self.clock()
            self._extra.append((now, tokens))
            self._day_add(now, tokens)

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
            "tpd_used": self._day_total,
            "tpd_limit": self.tpd,
            "cooldown_s": max(0.0, round(self.cooldown_until - now, 1)),
        }
