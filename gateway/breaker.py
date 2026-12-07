"""Per-provider circuit breaker: closed -> open after N straight failures -> half-open probe -> closed."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum


class State(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class CircuitBreaker:
    failure_threshold: int = 5
    reset_after_s: float = 30.0
    clock: callable = field(default=time.monotonic, repr=False)

    failures: int = 0
    opened_at: float | None = None
    _probe_in_flight: bool = False

    @property
    def state(self) -> State:
        if self.opened_at is None:
            return State.CLOSED
        if self.clock() - self.opened_at >= self.reset_after_s:
            return State.HALF_OPEN
        return State.OPEN

    def allow(self) -> bool:
        """Should we send a request to this provider right now?"""
        s = self.state
        if s is State.CLOSED:
            return True
        if s is State.HALF_OPEN and not self._probe_in_flight:
            self._probe_in_flight = True  # let exactly one probe through
            return True
        return False

    def record_success(self) -> None:
        self.failures = 0
        self.opened_at = None
        self._probe_in_flight = False

    def release(self) -> None:
        """The call ended without saying anything about provider health (e.g. a 429 or a client error).
        Free the half-open probe slot so the next request can probe instead of the breaker sticking."""
        self._probe_in_flight = False

    def record_failure(self) -> None:
        self._probe_in_flight = False
        if self.state is State.HALF_OPEN:
            self.opened_at = self.clock()  # probe failed: stay open for another window
            return
        self.failures += 1
        if self.failures >= self.failure_threshold:
            self.opened_at = self.clock()
