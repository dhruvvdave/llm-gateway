"""Does GATEWAY_LOG_RETENTION_DAYS keep the request log's file from growing forever? Real SQLite file.

Simulates 90 days at 10,000 requests a day, written a day at a time, with the hourly prune run once a
day as the gateway would. Reports the file size at the end and the longest a prune batch held the log
(request writes wait behind it).

    python loadtest/retention.py --days 90 --per-day 10000 --keep 14
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gateway.storage import RequestLog

ROW = ("rules", "auto", "fast", "groq", "ok", 1, 0, 412.5, 40, 100, 0.000043, None, None, "k_1a2b3c")
COLS = ("ts, policy, requested_model, served_model, provider, status, attempts, cache_hit, latency_ms, "
        "prompt_tokens, completion_tokens, shadow_cost_usd, run_tag, error, key_id")


async def run(keep_days: float, days: int, per_day: int) -> dict:
    path = Path(tempfile.mkdtemp()) / "requests.db"
    log = RequestLog(str(path))
    start = time.time() - days * 86400
    longest = 0.0
    for day in range(days):
        t0 = start + day * 86400
        rows = [(t0 + i * 86400 / per_day, *ROW) for i in range(per_day)]
        with log._conn:
            log._conn.executemany(f"INSERT INTO requests ({COLS}) VALUES ({', '.join('?' * 15)})", rows)
        if keep_days:
            orig = log._delete_batch

            def timed(before, batch, orig=orig):
                nonlocal longest
                s = time.perf_counter()
                n = orig(before, batch)
                longest = max(longest, time.perf_counter() - s)
                return n

            log._delete_batch = timed
            await log.prune(t0 + 86400 - keep_days * 86400)
            log._delete_batch = orig
    log._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    rows = log.query("SELECT COUNT(*) AS n FROM requests")[0]["n"]
    return {"rows_kept": rows, "file_mb": round(path.stat().st_size / 1e6, 1),
            "longest_batch_ms": round(longest * 1000, 1)}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=90)
    ap.add_argument("--per-day", type=int, default=10000)
    ap.add_argument("--keep", type=float, default=14)
    a = ap.parse_args()
    before = asyncio.run(run(0, a.days, a.per_day))
    after = asyncio.run(run(a.keep, a.days, a.per_day))
    print(f"{'':18}{'keep all':>10}{f'keep {a.keep:g} d':>12}")
    for k in before:
        print(f"{k:18}{before[k]:>10}{after[k]:>12}")


if __name__ == "__main__":
    main()
