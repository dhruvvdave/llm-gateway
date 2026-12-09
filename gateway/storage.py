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
    status TEXT NOT NULL,          -- ok | error | cancelled (client stopped reading a stream)
    attempts INTEGER NOT NULL,
    cache_hit INTEGER NOT NULL,
    latency_ms REAL NOT NULL,
    ttft_ms REAL,                  -- time to first token, streamed requests only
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
        # Several worker processes may share one file: WAL lets them write without "database is locked".
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=10)
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(requests)")}
        if "ttft_ms" not in cols:  # databases created before streaming
            self._conn.execute("ALTER TABLE requests ADD COLUMN ttft_ms REAL")
            self._conn.commit()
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

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        self._conn.row_factory = sqlite3.Row
        return list(self._conn.execute(sql, params))

    def close(self) -> None:
        self._conn.close()
