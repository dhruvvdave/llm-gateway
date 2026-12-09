"""OpenTelemetry tracing: one trace per request, with spans for the routing decision, each model the
fallback chain tried, and each upstream attempt.

Off unless an OTLP endpoint is set. With OTEL_EXPORTER_OTLP_ENDPOINT (or ..._TRACES_ENDPOINT) unset the
OpenTelemetry API hands out non-recording spans, which cost well under a microsecond each.

    OTEL_EXPORTER_OTLP_ENDPOINT=http://jaeger:4318   turn tracing on (OTLP over HTTP)
    OTEL_SERVICE_NAME=llm-gateway                     name shown in Jaeger (default llm-gateway)
    OTEL_TRACES_SAMPLER=parentbased_traceidratio      standard sampler variables work too, e.g.
    OTEL_TRACES_SAMPLER_ARG=0.1                       keep 10% of traces on a busy box

A trace looks like this:

    POST /v1/chat/completions                 server span (FastAPI's own); x-trace-id response header
      route                                   policy, chosen model, served model, attempts, shadow cost
        cascade                               cascade only: one event per step with its confidence
          model fast                          one span per model asked for (a fallback chain)
            chat openai/gpt-oss-20b           one CLIENT span per upstream attempt: status, tokens, error
            chat openai/gpt-oss-20b           ... a retry
          model strong                        an escalation

Prompts and answers are never put on spans: they may be private, and the trace backend keeps them.
"""

from __future__ import annotations

import logging
import os

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

log = logging.getLogger("gateway.tracing")

tracer = trace.get_tracer("llm-gateway")
TRACED_PREFIXES = ("/v1/",)

# FastAPI (0.142+) opens the server span itself: route name, status code, incoming W3C traceparent, and it
# ends the span when the last byte of a streamed reply is sent. Only API calls are traced; health checks,
# /metrics scrapes and the UI's static files would be noise. FastAPI's own HTTP metrics and per-operation
# spans are off: Prometheus already has the metrics, and the router's spans say more than "endpoint".
FASTAPI_TELEMETRY = {
    "exclude": lambda scope: not scope.get("path", "").startswith(TRACED_PREFIXES),
    "metrics": False,
    "logs": False,
    "operation_spans": False,
}


def endpoint_configured() -> bool:
    if os.environ.get("OTEL_SDK_DISABLED", "").lower() == "true":
        return False
    return bool(os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"))


_provider = None


def setup_tracing():
    """Install an exporting tracer provider if an OTLP endpoint is configured. Safe to call more than once.
    Returns the SDK provider (for shutdown), or None when tracing is off."""
    global _provider
    if _provider is not None or not endpoint_configured():
        return _provider
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider

    resource = Resource.create({"service.name": os.environ.get("OTEL_SERVICE_NAME") or "llm-gateway"})
    provider = TracerProvider(resource=resource)  # the sampler comes from OTEL_TRACES_SAMPLER if set
    provider.add_span_processor(span_processor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    _provider = provider
    log.info("tracing on: exporting spans over OTLP/HTTP")
    return provider


def span_processor(exporter):
    """Export in batches on a background thread, so a slow or missing collector never delays a request; if
    the queue fills, spans are dropped rather than held in memory.

    Batches are smaller and more frequent than the SDK default (512 spans every 5 s). Encoding a batch holds
    Python's GIL, so a 512-span batch stalls whatever request is running for ~15 ms: measured p99 of the
    gateway's own work went from 4 ms to 20 ms. 64 spans every 0.5 s cut that to ~7 ms at the same total
    cost (loadtest/trace_overhead.py). OTEL_BSP_* environment variables still override both.
    """
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    return BatchSpanProcessor(
        exporter,
        max_export_batch_size=None if "OTEL_BSP_MAX_EXPORT_BATCH_SIZE" in os.environ else 64,
        schedule_delay_millis=None if "OTEL_BSP_SCHEDULE_DELAY" in os.environ else 500,
    )


def trace_id_hex(span: trace.Span) -> str | None:
    ctx = span.get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid and ctx.trace_flags.sampled else None


def current_trace_id() -> str | None:
    return trace_id_hex(trace.get_current_span())


def event(name: str, **attrs) -> None:
    """Add an event to the current span (a no-op when tracing is off)."""
    span = trace.get_current_span()
    if span.is_recording():
        span.add_event(name, {k: v for k, v in attrs.items() if v is not None})


def set_attrs(span: trace.Span, **attrs) -> None:
    """Set the attributes that have a value (None and empty lists are left off)."""
    if span.is_recording():
        span.set_attributes({k: v for k, v in attrs.items() if v is not None and v != []})


def fail(span: trace.Span, message: str) -> None:
    if span.is_recording():
        span.set_status(Status(StatusCode.ERROR, message[:300]))

