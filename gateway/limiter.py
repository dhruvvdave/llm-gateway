"""How many calls a provider may have open at once, per process.

A local model on a laptop serves one or two requests at a time and queues the rest: each request behind
it waits for every one ahead to finish generating. Past the limit a request waits at most queue_ms for a
free slot, then goes to the next model in its chain instead of joining that queue.

A slot is a lease: if a holder never gives it back (a stream whose client vanished before it began), it
expires after max_hold_s, so a leak costs capacity for a while instead of forever.
"""

from __future__ import annotations

import asyncio
import itertools
import time


class ConcurrencyLimit:
    def __init__(self, limit: int, max_hold_s: float = 300, clock=time.monotonic):
        self.limit = limit
        self.max_hold_s = max_hold_s
        self.clock = clock
        self._held: dict[int, float] = {}  # lease id -> when taken
        self._ids = itertools.count()
        self._freed = asyncio.Event()

    def in_use(self) -> int:
        now = self.clock()
        for lease, since in list(self._held.items()):
            if now - since > self.max_hold_s:
                del self._held[lease]
        return len(self._held)

    def try_acquire(self) -> int | None:
        if self.in_use() >= self.limit:
            return None
        lease = next(self._ids)
        self._held[lease] = self.clock()
        return lease

    async def acquire(self, wait_s: float) -> int | None:
        """A lease id, or None if no slot came free within wait_s."""
        if (lease := self.try_acquire()) is not None or wait_s <= 0:
            return lease
        deadline = time.monotonic() + wait_s
        while (left := deadline - time.monotonic()) > 0:
            self._freed.clear()
            if (lease := self.try_acquire()) is not None:  # after clear(), so a release now isn't missed
                return lease
            try:
                await asyncio.wait_for(self._freed.wait(), min(left, 1.0))  # wake now and then for expiries
            except TimeoutError:
                pass
        return self.try_acquire()

    def release(self, lease: int | None) -> None:
        if lease is not None and self._held.pop(lease, None) is not None:
            self._freed.set()


class RetryBudget:
    """Retries allowed as a share of first attempts, per provider (Envoy and Finagle call this a retry budget).

    Each first attempt adds `ratio` to a balance and each retry spends 1, so over time retries stay under
    that share of traffic. When a provider fails half its calls, retrying each one two more times nearly
    doubles the load on it (and the free-tier quota it burns) for little gain; past the budget, a failed
    call goes straight to the next model in its chain. The balance starts full, up to `burst`, so a quiet
    gateway still retries the odd failure.
    """

    def __init__(self, ratio: float, burst: float = 10.0):
        self.ratio = ratio
        self.burst = burst
        self.balance = burst

    def on_first_attempt(self) -> None:
        self.balance = min(self.burst, self.balance + self.ratio)

    def try_spend(self) -> bool:
        if self.balance >= 1:
            self.balance -= 1
            return True
        return False
