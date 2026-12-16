"""Request log: group commit keeps every row, and a write returns only once its row is committed."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from gateway.storage import RequestLog

ROW = {"policy": "rules", "requested_model": "auto", "status": "ok", "attempts": 1, "cache_hit": 0, "latency_ms": 1.0,
           "prompt_tokens": 1, "completion_tokens": 1, "shadow_cost_usd": 0.0}


async def test_concurrent_writes_share_commits(tmp_path):
    log = RequestLog(str(tmp_path / "r.db"))
    commits = []
    real = log._insert_many
    log._insert_many = lambda rows: (commits.append(len(rows)), real(rows))[1]
    await asyncio.gather(*(log.write(**ROW, key_id=f"k{i % 3}") for i in range(100)))
    assert sum(commits) == 100 and len(commits) < 10  # batched, not one transaction per row
    other = sqlite3.connect(tmp_path / "r.db")  # committed: visible to another connection
    assert other.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 100


async def test_rows_with_different_columns(tmp_path):
    log = RequestLog(str(tmp_path / "r.db"))
    await asyncio.gather(log.write(**ROW), log.write(**ROW, ttft_ms=12.0), log.write(**ROW, error="boom"))
    rows = log.query("SELECT ttft_ms, error FROM requests ORDER BY id")
    assert {(r["ttft_ms"], r["error"]) for r in rows} == {(None, None), (12.0, None), (None, "boom")}


async def test_failed_commit_reaches_every_writer(tmp_path):
    log = RequestLog(str(tmp_path / "r.db"))
    results = await asyncio.gather(log.write(**ROW), log.write(**ROW, no_such_column=1), return_exceptions=True)
    assert all(isinstance(r, sqlite3.OperationalError) for r in results)
    await log.write(**ROW)  # the log still works afterwards
    assert log.query("SELECT COUNT(*) AS n FROM requests")[0]["n"] == 1


async def test_cancelled_writer_does_not_cancel_the_batch(tmp_path):
    log = RequestLog(str(tmp_path / "r.db"))
    first = asyncio.ensure_future(log.write(**ROW))
    second = asyncio.ensure_future(log.write(**ROW))
    await asyncio.sleep(0)
    first.cancel()
    await second
    with pytest.raises(asyncio.CancelledError):
        await first
    await asyncio.sleep(0.05)
    assert log.query("SELECT COUNT(*) AS n FROM requests")[0]["n"] == 2
