"""Prometheus metrics. Scraped at /metrics."""

from prometheus_client import Counter, Gauge, Histogram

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
CACHE = Counter("gateway_cache_total", "Response cache lookups", ["result"])
FALLBACKS = Counter("gateway_fallbacks_total", "Requests served by a model other than the first choice", ["from_model", "to_model"])
ESCALATIONS = Counter("gateway_cascade_escalations_total", "Cascade policy escalations", ["from_model", "to_model"])
BREAKER_OPEN = Gauge(
    "gateway_breaker_open", "1 if the provider's circuit breaker is open", ["provider"], multiprocess_mode="livemax"
)
QUOTA_SKIPS = Counter("gateway_quota_skips_total", "Times a provider was skipped to avoid a 429", ["provider"])
AUTH_FAILURES = Counter("gateway_auth_failures_total", "Requests refused for a missing or wrong API key")
CLIENT_RATE_LIMITED = Counter("gateway_client_rate_limited_total", "Requests refused by the per-key rate limit")
STATE_FALLBACKS = Counter(
    "gateway_state_fallbacks_total", "Redis calls that failed, so in-process state was used instead"
)
