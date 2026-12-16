"""Prometheus metrics. Scraped at /metrics."""

import os

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    multiprocess,
)
from prometheus_client.openmetrics import exposition as openmetrics

from .tracing import current_trace_id

LATENCY_BUCKETS = (0.05, 0.1, 0.25, 0.5, 0.75, 1, 1.5, 2, 3, 5, 8, 13, 20, 30, 60)

REQUESTS = Counter(
    "gateway_requests_total", "Client requests handled", ["policy", "model", "provider", "status"]
)
LATENCY = Histogram(
    "gateway_request_latency_seconds", "End-to-end request latency", ["model", "provider"], buckets=LATENCY_BUCKETS
)
TTFT = Histogram(
    "gateway_ttft_seconds", "Time to first token of streamed requests", ["model", "provider"], buckets=LATENCY_BUCKETS
)
UPSTREAM_LATENCY = Histogram(
    "gateway_upstream_latency_seconds", "Latency of single upstream calls", ["provider"], buckets=LATENCY_BUCKETS
)
UPSTREAM_ERRORS = Counter("gateway_upstream_errors_total", "Failed upstream calls", ["provider", "kind"])
TOKENS = Counter("gateway_tokens_total", "Tokens processed", ["model", "direction"])
SHADOW_COST = Counter("gateway_shadow_cost_usd_total", "What requests would have cost at paid prices", ["model"])
BASELINE_COST = Counter("gateway_baseline_cost_usd_total", "What the same requests would have cost sent straight to the baseline model (routing.baseline_model), at paid prices", ["policy"])
PROVIDER_BUSY = Counter("gateway_provider_busy_total", "Requests sent past a provider whose concurrency limit was full", ["provider"])
RETRY_BUDGET_EXHAUSTED = Counter("gateway_retry_budget_exhausted_total", "Failed calls not retried because the provider's retry budget was spent", ["provider"])
CACHE = Counter("gateway_cache_total", "Response cache lookups", ["result"])
FALLBACKS = Counter("gateway_fallbacks_total", "Requests served by a model other than the first choice", ["from_model", "to_model"])
ESCALATIONS = Counter("gateway_cascade_escalations_total", "Cascade policy escalations", ["from_model", "to_model"])
BREAKER_OPEN = Gauge(
    "gateway_breaker_open", "1 if the provider's circuit breaker is open", ["provider"], multiprocess_mode="livemax"
)
HEDGES = Counter(
    "gateway_hedges_total", "Hedged requests: a second call sent because the first was slow, and which won",
    ["model", "hedge_model", "winner"],
)
REDACTIONS = Counter("gateway_redactions_total", "Identifiers masked before a prompt left the gateway", ["kind"])
CONTEXT_SKIPS = Counter("gateway_context_skips_total", "Models skipped because the prompt plus max_tokens wouldn't fit their context window", ["model"])
COST_CAP_SKIPS = Counter("gateway_cost_cap_skips_total", "Models skipped because they could cost more than x-max-cost-usd", ["model"])
QUOTA_SKIPS = Counter("gateway_quota_skips_total", "Times a provider was skipped to avoid a 429", ["provider"])
AUTH_FAILURES = Counter("gateway_auth_failures_total", "Requests refused for a missing or wrong API key")
CLIENT_RATE_LIMITED = Counter("gateway_client_rate_limited_total", "Requests refused by the per-key rate limit")
DEADLINE_EXCEEDED = Counter("gateway_deadline_exceeded_total", "Requests that ran out of time (answered 504)")
BUDGET_DOWNGRADES = Counter(
    "gateway_budget_downgrades_total", "Auto requests sent to the budget model because the key was near its budget"
)
CLIENT_OVER_BUDGET = Counter("gateway_client_over_budget_total", "Requests refused by the per-key daily budget")
STATE_FALLBACKS = Counter(
    "gateway_state_fallbacks_total", "Redis calls that failed, so in-process state was used instead"
)


def exemplar() -> dict[str, str] | None:
    """The current trace id as a Prometheus exemplar, so Grafana can jump from a latency point to its trace."""
    tid = current_trace_id()
    return {"trace_id": tid} if tid else None


def exposition(accept: str | None) -> tuple[bytes, str]:
    """Exemplars only exist in the OpenMetrics format; Prometheus asks for it in its Accept header.
    With several workers (gateway/serve.py sets PROMETHEUS_MULTIPROC_DIR) every worker's numbers are added
    up from their files; prometheus_client's multiprocess mode keeps no exemplars, so there are none then."""
    registry = REGISTRY
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
    if accept and "application/openmetrics-text" in accept:
        return openmetrics.generate_latest(registry), openmetrics.CONTENT_TYPE_LATEST
    return generate_latest(registry), CONTENT_TYPE_LATEST
