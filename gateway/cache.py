"""Response cache for deterministic requests (temperature 0 or unset). In-memory LRU with TTL.

With stale_s, an entry is kept that much longer past its TTL, served only when no model can answer
(stale-if-error): an hour-old answer to the same question beats a 503."""

from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from typing import Any


class ResponseCache:
    def __init__(self, ttl_s: float = 3600, max_entries: int = 5000, clock=time.monotonic, stale_s: float = 0):
        self.ttl_s = ttl_s
        self.stale_s = stale_s
        self.max_entries = max_entries
        self.clock = clock
        self._data: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    @staticmethod
    def key(model: str, messages: list[dict], params: dict) -> str | None:
        if params.get("temperature") not in (None, 0, 0.0):
            return None  # sampling: caching would change behaviour
        blob = json.dumps({"m": model, "msgs": messages, "p": params}, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()

    def get(self, key: str | None, stale: bool = False) -> Any | None:
        """A fresh entry; with stale=True, also one past its TTL but within stale_s of it."""
        if key is None or key not in self._data:
            return None
        ts, value = self._data[key]
        age = self.clock() - ts
        if age > self.ttl_s + self.stale_s:
            del self._data[key]
            return None
        if age > self.ttl_s and not stale:
            return None
        self._data.move_to_end(key)
        return value

    def put(self, key: str | None, value: Any) -> None:
        if key is None:
            return
        self._data[key] = (self.clock(), value)
        self._data.move_to_end(key)
        while len(self._data) > self.max_entries:
            self._data.popitem(last=False)
