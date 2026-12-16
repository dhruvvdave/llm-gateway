"""What does one oversized request cost the gateway? Starts a real gateway (mock config) on :8013, no limit
(before) and with the default 4 MiB GATEWAY_MAX_BODY_BYTES (after), and sends one 50 MB chat request.

    python loadtest/body_limit.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx
import psutil

ROOT = Path(__file__).resolve().parent.parent


def measure(limit: str) -> dict:
    env = {**os.environ, "GATEWAY_CONFIG": "config/mock.yaml", "GATEWAY_DB": str(Path(tempfile.mkdtemp()) / "r.db"),
           "MOCK_BASE_URL": "http://127.0.0.1:9/v1", "GATEWAY_MAX_BODY_BYTES": limit}
    proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "--factory", "gateway.main:create_app", "--port", "8013"],
                            cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                httpx.get("http://127.0.0.1:8013/health", timeout=1)
                break
            except httpx.HTTPError:
                time.sleep(0.1)
        p = psutil.Process(proc.pid)
        rss0 = p.memory_info().rss
        body = json.dumps({"model": "mock-small", "messages": [{"role": "user", "content": "x" * 50_000_000}]})
        peak, done = [rss0], threading.Event()

        def sample() -> None:
            while not done.is_set():
                peak[0] = max(peak[0], p.memory_info().rss)
                time.sleep(0.005)

        threading.Thread(target=sample, daemon=True).start()
        t0 = time.perf_counter()
        r = httpx.post("http://127.0.0.1:8013/v1/chat/completions", content=body,
                       headers={"content-type": "application/json"}, timeout=120)
        elapsed = time.perf_counter() - t0
        done.set()
        return {"status": r.status_code, "seconds": round(elapsed, 2), "peak_rss_growth_mb": round((peak[0] - rss0) / 1e6)}
    finally:
        proc.terminate()
        proc.wait(10)


def main() -> None:
    before, after = measure("0"), measure("")
    print(f"{'':16}{'no limit':>10}{'4 MiB':>10}")
    for k in before:
        print(f"{k:16}{before[k]:>10}{after[k]:>10}")


if __name__ == "__main__":
    main()
