"""How much CPU does tracing add to one request? In-process, no network, no Docker.

Sends N requests through the whole app (middleware, routing, cascade, metrics, SQLite log) with an upstream
that answers instantly, so what's measured is the gateway's own work. Runs with tracing off, then on (the gateway's batching settings), with
spans encoded to OTLP protobuf exactly as they would be sent, then dropped. Rounds alternate to cancel drift.

    python loadtest/trace_overhead.py            # cascade policy, 2000 requests x 5 rounds per mode

The Locust runs in the README measure the same thing end to end; this isolates the per-request cost.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def upstream(request: httpx.Request) -> httpx.Response:
    # The cheap model is unsure half the time, so the cascade escalates and traces have both steps.
    conf = 0.4 if hash(request.content) % 2 else 0.9
    content = f'{{"category": "transport", "confidence": {conf}}}'
    return httpx.Response(200, json={
        "id": "x", "object": "chat.completion", "created": 0, "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 40, "completion_tokens": 12, "total_tokens": 52},
    })


class EncodeAndDrop:
    """Exporter that does the OTLP protobuf encoding work and throws the bytes away."""

    def export(self, spans):
        from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
        from opentelemetry.sdk.trace.export import SpanExportResult

        encode_spans(spans).SerializeToString()
        return SpanExportResult.SUCCESS

    def shutdown(self):
        pass

    def force_flush(self, timeout_millis=None):
        return True


async def run(app, n: int, policy: str) -> list[float]:
    times = []
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://gw") as client:
        for i in range(n):
            body = {"model": "auto", "max_tokens": 40, "temperature": 0.2,
                    "messages": [{"role": "user", "content": f"UBER *TRIP $14.80 #{i}"}]}
            t0 = time.perf_counter()
            r = await client.post("/v1/chat/completions", json=body, headers={"x-routing-policy": policy})
            times.append((time.perf_counter() - t0) * 1000)
            assert r.status_code == 200, r.text
    return times


def child(mode: str, n: int, policy: str) -> list[float]:
    """One measurement in a fresh process, so "off" is truly off: no tracer provider installed at all,
    exactly like a gateway without OTEL_EXPORTER_OTLP_ENDPOINT."""
    os.environ["GATEWAY_DB"] = str(Path(tempfile.mkdtemp()) / "bench.db")
    os.environ["MOCK_BASE_URL"] = "http://mock/v1"
    provider = None
    if mode == "on":
        from opentelemetry import trace
        from opentelemetry.sdk.trace import TracerProvider

        from gateway.tracing import span_processor

        provider = TracerProvider()
        provider.add_span_processor(span_processor(EncodeAndDrop()))  # the gateway's own batching settings
        trace.set_tracer_provider(provider)

    from gateway.config import load_settings
    from gateway.main import create_app

    settings = load_settings(ROOT / "config/mock.yaml")
    settings.cache["enabled"] = False

    async def bench():
        app = create_app(settings, transport=httpx.MockTransport(upstream))
        async with app.router.lifespan_context(app):
            await run(app, 300, policy)  # warm-up
            return await run(app, n, policy)

    times = asyncio.run(bench())
    if provider is not None:
        provider.shutdown()
    return times


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("-n", type=int, default=2000)
    ap.add_argument("--rounds", type=int, default=5)
    ap.add_argument("--policy", default="cascade")
    ap.add_argument("--child", choices=["off", "on"], help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.child:
        print(json.dumps(child(args.child, args.n, args.policy)))
        return

    res = {"off": [], "on": []}
    for _ in range(args.rounds):
        for mode in ("off", "on"):
            out = subprocess.run(
                [sys.executable, __file__, "--child", mode, "-n", str(args.n), "--policy", args.policy],
                check=True, capture_output=True, text=True, env={**os.environ, "OTEL_EXPORTER_OTLP_ENDPOINT": ""},
            ).stdout
            res[mode] += json.loads(out.strip().splitlines()[-1])
    print(f"policy={args.policy}, {args.n} requests x {args.rounds} rounds per mode, upstream answers instantly")
    print(f"{'tracing':8} {'mean ms':>8} {'p50 ms':>8} {'p99 ms':>8}")
    for mode, t in res.items():
        q = statistics.quantiles(t, n=100)
        print(f"{mode:8} {statistics.fmean(t):8.3f} {q[49]:8.3f} {q[98]:8.3f}")
    off, on = (statistics.fmean(res[m]) for m in ("off", "on"))
    print(f"tracing adds {on - off:.3f} ms of gateway work per request ({(on - off) / off * 100:.1f}%)")


if __name__ == "__main__":
    main()
