"""Requests in flight during a restart: Docker's default 10 s stop grace vs 60 s. Real processes, mock config.

20 requests that each take 15 s upstream (mock-large: 2.5 x 6 s) (a slow free tier, a long answer) are in flight when the gateway
gets SIGTERM, as on `docker compose up -d` after a config change. Docker sends SIGKILL after the stop grace
period; the gateway drains for up to GATEWAY_DRAIN_S (50 s).

    python loadtest/drain.py
"""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent


def wait_up(url: str) -> None:
    for _ in range(100):
        try:
            httpx.get(url, timeout=1)
            return
        except httpx.HTTPError:
            time.sleep(0.1)
    raise RuntimeError(f"{url} didn't come up")


async def run(grace_s: float) -> dict:
    env = {**os.environ, "MOCK_LATENCY_MS": "6000", "MOCK_LATENCY_SIGMA": "0"}
    mock = subprocess.Popen([sys.executable, "-m", "uvicorn", "mock_provider.app:app", "--port", "9100"], cwd=ROOT,  # noqa: ASYNC220
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # The mock config gives up on the mock after 10 s; a slow real provider gets 30-60 s.
    cfg = Path(tempfile.mkdtemp()) / "mock.yaml"
    cfg.write_text((ROOT / "config/mock.yaml").read_text().replace("timeout_s: 10", "timeout_s: 60"))
    gw_env = {**os.environ, "GATEWAY_CONFIG": str(cfg), "PORT": "8014", "HOST": "127.0.0.1",
              "GATEWAY_DB": str(Path(tempfile.mkdtemp()) / "r.db"), "MOCK_BASE_URL": "http://127.0.0.1:9100/v1"}
    gw = subprocess.Popen([sys.executable, "-m", "gateway.serve"], cwd=ROOT, env=gw_env,  # noqa: ASYNC220
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_up("http://127.0.0.1:9100/docs")
        wait_up("http://127.0.0.1:8014/health")
        async with httpx.AsyncClient(timeout=120) as c:
            async def one(i):
                try:
                    r = await c.post("http://127.0.0.1:8014/v1/chat/completions", json={
                        "model": "mock-large", "messages": [{"role": "user", "content": f"q{i}"}]})
                    return r.status_code == 200
                except httpx.HTTPError:
                    return False

            tasks = [asyncio.ensure_future(one(i)) for i in range(20)]
            await asyncio.sleep(2)
            gw.send_signal(signal.SIGTERM)  # docker stop
            t0 = time.perf_counter()
            while gw.poll() is None and time.perf_counter() - t0 < grace_s:
                await asyncio.sleep(0.1)
            killed = gw.poll() is None
            if killed:
                gw.kill()  # what Docker does when the grace period runs out
            ok = sum(await asyncio.gather(*tasks))
        return {"in_flight": 20, "completed": ok, "cut_off": 20 - ok, "sigkilled": killed}
    finally:
        for p in (gw, mock):
            if p.poll() is None:
                p.kill()


def main() -> None:
    before = asyncio.run(run(10))
    after = asyncio.run(run(60))
    print(f"{'':12}{'10 s':>8}{'60 s':>8}")
    for k in before:
        print(f"{k:12}{before[k]!s:>8}{after[k]!s:>8}")


if __name__ == "__main__":
    main()
