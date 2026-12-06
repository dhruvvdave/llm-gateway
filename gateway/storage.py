"""Request log in SQLite. One row per client request; the eval and results scripts read it."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    policy TEXT NOT NULL,
    requested_model TEXT NOT NULL,
    served_model TEXT,
    provider TEXT,
    status TEXT NOT NULL,          -- ok | error
    attempts INTEGER NOT NULL,
    cache_hit INTEGER NOT NULL,
    latency_ms REAL NOT NULL,
    prompt_tokens INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    shadow_cost_usd REAL NOT NULL,
    run_tag TEXT,                  -- x-run-tag header, groups eval / load-test runs
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_requests_run ON requests(run_tag);
"""


class RequestLog:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.executescript(SCHEMA)
        self._lock = asyncio.Lock()

    async def write(self, **row) -> None:
        row.setdefault("ts", time.time())
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        async with self._lock:
            await asyncio.to_thread(self._insert, f"INSERT INTO requests ({cols}) VALUES ({marks})", tuple(row.values()))

    def _insert(self, sql: str, values: tuple) -> None:
        self._conn.execute(sql, values)
        self._conn.commit()

    async def recent(self, limit: int = 50) -> list[dict]:
        """Newest rows first, for the UI. Reads under the write lock so they never interleave with an insert."""
        async with self._lock:
            rows = await asyncio.to_thread(
                self.query,
                "SELECT id, ts, policy, requested_model, served_model, provider, status, attempts, cache_hit,"
                " latency_ms, prompt_tokens, completion_tokens, shadow_cost_usd, run_tag, error"
                " FROM requests ORDER BY id DESC LIMIT ?",
                (limit,),
            )
        return [dict(r) for r in rows]

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        self._conn.row_factory = sqlite3.Row
        return list(self._conn.execute(sql, params))

    def close(self) -> None:
        self._conn.close()
