"""Request log in SQLite. One row per client request; the eval and results scripts read it."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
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
    error TEXT,
    key_id TEXT                    -- which API key (a hash label, see auth.key_id); "open" without keys
);
CREATE INDEX IF NOT EXISTS idx_requests_run ON requests(run_tag);
"""
INDEXES = "CREATE INDEX IF NOT EXISTS idx_requests_ts ON requests(ts);"
COLUMNS = ("ts", "policy", "requested_model", "served_model", "provider", "status", "attempts", "cache_hit",
           "latency_ms", "ttft_ms", "prompt_tokens", "completion_tokens", "shadow_cost_usd", "run_tag", "error",
           "key_id")
ROW_MARKS = "(" + ", ".join("?" * len(COLUMNS)) + ")"
ROWS_PER_INSERT = 500  # 16 columns x 500 = 8,000 bound values, under SQLite's 32,766


class RequestLog:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # Several worker processes may share one file: WAL lets them write without "database is locked".
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=10)
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
            # In WAL mode NORMAL syncs at checkpoints, not on every commit: a power cut can lose the last
            # moments of the log but can't corrupt it, and that's fine for a request log.
            self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.executescript(SCHEMA)
        cols = {row[1] for row in self._conn.execute("PRAGMA table_info(requests)")}
        if "ttft_ms" not in cols:  # databases created before streaming
            self._conn.execute("ALTER TABLE requests ADD COLUMN ttft_ms REAL")
        if "key_id" not in cols:  # databases created before per-key usage
            self._conn.execute("ALTER TABLE requests ADD COLUMN key_id TEXT")
        self._conn.executescript(INDEXES)
        self._conn.commit()
        self._lock = asyncio.Lock()
        # One connection, used from worker threads (writes, prunes, /admin/usage) and the event loop
        # (tests, scripts): Python's sqlite3 doesn't serialize that for us.
        self._conn_lock = threading.Lock()
        self._pending: list[dict] = []
        self._batch: asyncio.Future | None = None

    async def write(self, **row) -> None:
        """Returns once the row is committed. Rows written before the next commit runs (the requests that
        finished in the same turn of the event loop) share it: one transaction per batch, not per request."""
        row.setdefault("ts", time.time())
        self._pending.append(row)
        if self._batch is None:
            self._batch = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().create_task(self._flush())
        await asyncio.shield(self._batch)  # a client that goes away doesn't cancel everyone's commit

    async def _flush(self) -> None:
        async with self._lock:  # one commit at a time; whatever arrives meanwhile waits for the next
            rows, self._pending = self._pending, []
            batch, self._batch = self._batch, None
            try:
                # On the event loop, not a worker thread: a batch is one statement and one commit that doesn't
                # wait for the disk (WAL, synchronous=NORMAL), well under a millisecond, while handing it to a
                # thread and getting the GIL back cost more than the write (end-to-end 176 -> 205 req/s).
                self._insert_many(rows)
            except Exception as e:  # noqa: BLE001 - every writer in the batch gets the error
                batch.set_exception(e)
            else:
                batch.set_result(None)

    def _insert_many(self, rows: list[dict]) -> None:
        # One multi-row INSERT rather than executemany: executemany steps SQLite once per row, letting go of
        # the GIL each time, and getting it back from a busy event loop can take a few ms per row.
        unknown = {k for row in rows for k in row} - set(COLUMNS)
        if unknown:
            raise sqlite3.OperationalError(f"table requests has no column named {min(unknown)}")
        cols = ", ".join(COLUMNS)
        with self._conn_lock, self._conn:  # one transaction
            for i in range(0, len(rows), ROWS_PER_INSERT):
                chunk = rows[i:i + ROWS_PER_INSERT]
                marks = ", ".join([ROW_MARKS] * len(chunk))
                values = [row.get(c) for row in chunk for c in COLUMNS]
                self._conn.execute(f"INSERT INTO requests ({cols}) VALUES {marks}", values)

    async def prune(self, before: float, batch: int = 5000) -> int:
        """Delete rows older than a time, a batch per transaction so request writes aren't held up long."""
        deleted = 0
        while True:
            async with self._lock:
                n = await asyncio.to_thread(self._delete_batch, before, batch)
            deleted += n
            if n < batch:
                return deleted

    def _delete_batch(self, before: float, batch: int) -> int:
        with self._conn_lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM requests WHERE id IN (SELECT id FROM requests WHERE ts < ? ORDER BY id LIMIT ?)",
                (before, batch),
            )
            return cur.rowcount

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._conn_lock:
            cur = self._conn.cursor()
            cur.row_factory = sqlite3.Row
            return list(cur.execute(sql, params))

    def usage(self, since: float) -> list[dict]:
        """Per key since a time: requests, errors, cache hits, tokens, shadow cost, mean latency."""
        rows = self.query(
            """SELECT COALESCE(key_id, 'open') AS key_id, COUNT(*) AS requests,
                      SUM(status = 'error') AS errors, SUM(cache_hit) AS cache_hits,
                      SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens,
                      ROUND(SUM(shadow_cost_usd), 6) AS shadow_cost_usd,
                      ROUND(AVG(CASE WHEN status = 'ok' THEN latency_ms END), 1) AS mean_latency_ms
               FROM requests WHERE ts >= ? GROUP BY COALESCE(key_id, 'open') ORDER BY shadow_cost_usd DESC""",
            (since,),
        )
        return [dict(r) for r in rows]

    def close(self) -> None:
        with self._conn_lock:
            self._conn.close()
