"""Response cache for deterministic requests (temperature 0 or unset). In-memory LRU with TTL."""

from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from typing import Any


class ResponseCache:
    def __init__(self, ttl_s: float = 3600, max_entries: int = 5000, clock=time.monotonic):
        self.ttl_s = ttl_s
        self.max_entries = max_entries
        self.clock = clock
        self._data: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    @staticmethod
    def key(model: str, messages: list[dict], params: dict) -> str | None:
        if params.get("temperature") not in (None, 0, 0.0):
            return None  # sampling: caching would change behaviour
        blob = json.dumps({"m": model, "msgs": messages, "p": params}, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()

    def get(self, key: str | None) -> Any | None:
        if key is None or key not in self._data:
            return None
        ts, value = self._data[key]
        if self.clock() - ts > self.ttl_s:
            del self._data[key]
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
