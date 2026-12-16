"""How closely does the per-key daily budget hold under concurrent load? In-process, against the real mock.

The gateway app and the mock provider (mock_provider/app.py, median 300 ms) both run in this process.
One key sends N requests, C at a time, with model="auto" and the fixed policy (mock-large); the run is
repeated without a budget (before), with one, and with one that downgrades to mock-small at 80%. The budget is checked before a request and charged after it, so requests already in flight when
it runs out can still finish: the overshoot is bounded by the cost of C requests.

    python loadtest/budget.py                       # 1000 requests, 20 at a time, $0.01 budget
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
import tempfile
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gateway.auth import AuthConfig
from gateway.config import load_settings
from gateway.main import create_app
from gateway.state import LocalState
from mock_provider import app as mock

KEY = "budget-loadtest-key-0123456789"


async def run(budget: float, n: int, concurrency: int, downgrade_at: float | None = None) -> dict:
    os.environ["GATEWAY_DB"] = str(Path(tempfile.mkdtemp()) / "req.db")
    settings = load_settings(ROOT / "config/mock.yaml")
    settings.providers["mock"].base_url = "http://mock/v1"
    app = create_app(settings, transport=httpx.ASGITransport(app=mock.app),
                     auth=AuthConfig(keys=[KEY], daily_budget_usd=budget, downgrade_at=downgrade_at),
                     state=LocalState())
    sem = asyncio.Semaphore(concurrency)
    spent, ok, refused, cheap = 0.0, 0, 0, 0
    async with app.router.lifespan_context(app):
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw")

        async def one(i: int) -> None:
            nonlocal spent, ok, refused, cheap
            async with sem:
                r = await client.post(
                    "/v1/chat/completions",
                    headers={"x-api-key": KEY, "x-cache": "bypass", "x-routing-policy": "fixed"},
                    json={"model": "auto", "messages": [{"role": "user", "content": f"q{i}"}]})
                if r.status_code == 200:
                    ok += 1
                    cheap += r.json()["x_gateway"]["policy"] == "budget"
                    spent += r.json()["x_gateway"]["shadow_cost_usd"]
                else:
                    refused += 1

        await asyncio.gather(*(one(i) for i in range(n)))
        await client.aclose()
    return {"ok": ok, "refused": refused, "spent": spent, "cheap": cheap}


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-n", type=int, default=1000)
    p.add_argument("--concurrency", type=int, default=20)
    p.add_argument("--budget", type=float, default=0.01)
    args = p.parse_args()
    mock.CONFIG.update(latency_ms=300, latency_sigma=0.5, error_rate=0, rate_limit_rps=0, stall_rate=0)
    print("| Budget | Requests served | On the budget model | Refused | Shadow $ spent by the key | Over budget |")
    print("|---|---|---|---|---|---|")
    for budget, down in ((0.0, None), (args.budget, None), (args.budget, 0.8)):
        r = await run(budget, args.n, args.concurrency, down)
        over = f"{(r['spent'] - budget) / budget:+.1%}" if budget else ""
        label = "none (before)" if not budget else f"${budget:g}" + (f", downgrade at {down:.0%}" if down else "")
        print(f"| {label} | {r['ok']} | {r['cheap']} | {r['refused']} | ${r['spent']:.4f} | {over} |")


if __name__ == "__main__":
    asyncio.run(main())
