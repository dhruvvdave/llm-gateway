"""Start the gateway with one or more worker processes: python -m gateway.serve

    GATEWAY_WORKERS   worker processes (default 1). One Python process uses one CPU core; on a 2-core
                      server, 2 workers can use both. With more than one, set REDIS_URL so the workers
                      share rate limits, quotas, breakers and the cache (gateway/state.py); without it,
                      each worker keeps its own and a 20/min key limit becomes 20/min per worker.
    HOST, PORT        default 0.0.0.0 and 8000
    GATEWAY_DRAIN_S   on SIGTERM, how long requests already in flight get to finish (default 50). Keep it
                      under the container's stop grace period (60 s in docker-compose.prod.yml), or Docker
                      kills them first.

With several workers, Prometheus counters live in files under PROMETHEUS_MULTIPROC_DIR so /metrics adds
up every worker instead of reporting whichever one answered the scrape.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile

import uvicorn

log = logging.getLogger("gateway")


def main() -> None:
    workers = max(1, int(os.environ.get("GATEWAY_WORKERS", "1") or 1))
    if workers > 1:
        metrics_dir = os.environ.setdefault(
            "PROMETHEUS_MULTIPROC_DIR", os.path.join(tempfile.gettempdir(), "gateway-metrics")
        )
        shutil.rmtree(metrics_dir, ignore_errors=True)  # counters from a previous run would be added in
        os.makedirs(metrics_dir, exist_ok=True)
        if not os.environ.get("REDIS_URL", "").strip():
            logging.basicConfig()
            log.warning("GATEWAY_WORKERS=%d without REDIS_URL: each worker enforces limits on its own", workers)
    uvicorn.run(
        "gateway.main:create_app", factory=True, workers=workers,
        host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8000")),
        proxy_headers=True,
        timeout_graceful_shutdown=int(os.environ.get("GATEWAY_DRAIN_S") or 50),
    )


if __name__ == "__main__":
    main()
