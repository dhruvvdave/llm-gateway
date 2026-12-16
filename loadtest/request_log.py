"""Request log write cost: one commit per row (before) vs group commit (after). In-process, real SQLite file.

Every request writes one row when it finishes. Before, each row was its own transaction, synced to disk on
commit; now rows that arrive while a commit is running share the next one, and WAL syncs at checkpoints.
5,000 rows written by 50 concurrent writers at a time, as 50 requests finishing together would.

    python loadtest/request_log.py [--dir /path/on/the/disk/to/test]
"""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gateway.storage import SCHEMA, RequestLog

ROW = {"policy": "rules", "requested_model": "auto", "served_model": "fast", "provider": "groq", "status": "ok",
       "attempts": 1, "cache_hit": 0, "latency_ms": 412.5, "prompt_tokens": 40, "completion_tokens": 100,
       "shadow_cost_usd": 0.000043, "run_tag": None, "error": None, "key_id": "k_1a2b3c"}


class PerRowLog:
    """The log as it was: a lock, and one INSERT + COMMIT per row with the default synchronous=FULL."""

    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._lock = asyncio.Lock()

    async def write(self, **row) -> None:
        row.setdefault("ts", time.time())
        sql = f"INSERT INTO requests ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})"
        async with self._lock:
            await asyncio.to_thread(self._insert, sql, tuple(row.values()))

    def _insert(self, sql, values) -> None:
        self._conn.execute(sql, values)
        self._conn.commit()


async def bench(cls, directory: str, n: int, concurrency: int) -> dict:
    path = str(Path(tempfile.mkdtemp(dir=directory)) / "requests.db")
    log = cls(path)
    waits: list[float] = []

    async def one() -> None:
        t0 = time.perf_counter()
        await log.write(**ROW)
        waits.append(time.perf_counter() - t0)

    t0 = time.perf_counter()
    for _ in range(n // concurrency):
        await asyncio.gather(*(one() for _ in range(concurrency)))
    elapsed = time.perf_counter() - t0
    waits.sort()
    rows = sqlite3.connect(path).execute("SELECT COUNT(*) FROM requests").fetchone()[0]
    return {"rows": rows, "rows_per_s": round(rows / elapsed), "p50_wait_ms": round(waits[len(waits) // 2] * 1000, 2),
            "p99_wait_ms": round(waits[int(len(waits) * 0.99)] * 1000, 2)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=None, help="where to put the test database (default: a temp dir)")
    ap.add_argument("--n", type=int, default=5000)
    ap.add_argument("--concurrency", type=int, default=50)
    a = ap.parse_args()
    before = asyncio.run(bench(PerRowLog, a.dir, a.n, a.concurrency))
    after = asyncio.run(bench(RequestLog, a.dir, a.n, a.concurrency))
    print(f"{'':14}{'per row':>10}{'group':>10}")
    for k in before:
        print(f"{k:14}{before[k]:>10}{after[k]:>10}")


if __name__ == "__main__":
    main()
