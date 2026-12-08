"""Locust load test against the gateway, which routes to the mock provider.

    docker compose --profile loadtest up -d   (mock-only gateway on :8001)
    locust -f loadtest/locustfile.py --host http://localhost:8001 \
        --headless -u 50 -r 10 -t 2m --csv results/load

Never point this at real free-tier providers: it burns quotas and breaks their terms.
Set MOCK_ERROR_RATE (or POST /admin/config on the mock) to watch retries and the breaker under load.
"""

import os
import random

from locust import HttpUser, between, task

POLICY = os.environ.get("LOAD_POLICY", "cascade")
SAMPLES = [
    "UBER *TRIP 4.2km downtown $14.80",
    "LOBLAWS #1123 groceries $86.12",
    "NETFLIX.COM monthly $16.49",
    "PAYROLL DEPOSIT ACME CORP $2,140.00",
    "SHELL 0441 fuel $52.30",
]


class GatewayUser(HttpUser):
    wait_time = between(0.1, 0.5)

    def on_start(self):
        if key := os.environ.get("GATEWAY_API_KEY"):
            self.client.headers["authorization"] = f"Bearer {key}"

    @task
    def classify(self):
        tx = random.choice(SAMPLES)
        # A random nonce defeats the response cache so we measure the routing path, not cache hits.
        self.client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "temperature": 0.2,
                "messages": [
                    {"role": "system", "content": "Classify the transaction. Reply as JSON {category, confidence}."},
                    {"role": "user", "content": f"{tx} [[expected:transport]] #{random.random():.6f}"},
                ],
                "max_tokens": 40,
            },
            headers={"x-routing-policy": POLICY, "x-run-tag": f"load-{POLICY}"},
            name=f"/v1/chat/completions [{POLICY}]",
        )
