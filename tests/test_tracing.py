"""Tracing: the span tree for routing, fallback, retries and the cascade, collected in memory."""

from __future__ import annotations

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from test_gateway import ask, completion, env  # noqa: F401  (env is a fixture)

from gateway import tracing

EXPORTER = InMemorySpanExporter()


@pytest.fixture
def spans(env):  # noqa: F811
    # The global provider can be set once per process; set it the first time and reuse it.
    if not isinstance(trace.get_tracer_provider(), TracerProvider):
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(EXPORTER))
        trace.set_tracer_provider(provider)
    EXPORTER.clear()
    yield env
    EXPORTER.clear()


def finished():
    return {s.name: s for s in EXPORTER.get_finished_spans()}, list(EXPORTER.get_finished_spans())


def children(all_spans, parent):
    return [s for s in all_spans if s.parent is not None and s.parent.span_id == parent.context.span_id]


def test_off_without_an_endpoint(monkeypatch):
    for var in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        monkeypatch.delenv(var, raising=False)
    assert not tracing.endpoint_configured()
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://jaeger:4318")
    assert tracing.endpoint_configured()
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    assert not tracing.endpoint_configured()


def test_request_trace_has_route_model_and_attempt_spans(spans):
    client, _, _ = spans
    r = ask(client, "hi", headers={"x-routing-policy": "rules"})
    assert r.status_code == 200
    by_name, all_spans = finished()

    server = by_name["POST /v1/chat/completions"]  # FastAPI's own server span
    assert server.kind == SpanKind.SERVER
    assert server.attributes["http.response.status_code"] == 200
    assert server.attributes["http.route"] == "/v1/chat/completions"
    assert r.headers["x-trace-id"] == format(server.context.trace_id, "032x")
    assert len({s.context.trace_id for s in all_spans}) == 1  # one trace

    route = by_name["route"]
    assert route.parent.span_id == server.context.span_id
    assert route.attributes["gateway.policy"] == "rules"
    assert route.attributes["gateway.served_model"] == "local-small"
    assert any(e.name == "routing.rule_matched" for e in route.events)

    model = by_name["model local-small"]
    assert model.parent.span_id == route.context.span_id
    attempt = by_name["chat qwen2.5:1.5b"]
    assert attempt.kind == SpanKind.CLIENT
    assert attempt.parent.span_id == model.context.span_id
    assert attempt.attributes["gen_ai.provider.name"] == "ollama"
    assert attempt.attributes["gen_ai.usage.input_tokens"] == 100
    assert attempt.attributes["gen_ai.response.finish_reasons"] == ("stop",)


def test_retries_and_fallback_are_visible(spans):
    client, fake, _ = spans
    fake.set("generativelanguage.googleapis.com", lambda b: httpx.Response(500, text="boom"))
    r = ask(client, model="strong")
    assert r.json()["x_gateway"]["served_model"] == "big-open"
    by_name, all_spans = finished()

    model = by_name["model strong"]
    attempts = children(all_spans, model)
    names = [s.name for s in sorted(attempts, key=lambda s: s.start_time)]
    assert names == ["chat gemini-3.5-flash-lite"] * 3 + ["chat openai/gpt-oss-120b"]
    failed = [s for s in attempts if s.status.status_code == StatusCode.ERROR]
    assert len(failed) == 3 and all(s.attributes["http.response.status_code"] == 500 for s in failed)
    assert model.attributes["gateway.fallback"] is True
    assert model.attributes["gateway.served_model"] == "big-open"
    assert [e.name for e in model.events].count("retry.backoff") == 2


def test_cascade_escalation_is_traced(spans):
    client, fake, _ = spans
    fake.set("api.groq.com", lambda b: httpx.Response(200, json=completion('{"category": "dining", "confidence": 0.4}')))
    fake.set("generativelanguage.googleapis.com",
             lambda b: httpx.Response(200, json=completion('{"category": "groceries", "confidence": 0.95}')))
    ask(client, "LOBLAWS", headers={"x-routing-policy": "cascade"})
    by_name, all_spans = finished()

    cascade = by_name["cascade"]
    assert {s.name for s in children(all_spans, cascade)} == {"model fast", "model strong"}
    esc = [e for e in cascade.events if e.name == "cascade.escalate"]
    assert len(esc) == 1 and esc[0].attributes["from_model"] == "fast" and esc[0].attributes["to_model"] == "strong"
    assert [e.attributes["confidence"] for e in cascade.events if e.name == "cascade.step"] == [0.4, 0.95]


def test_failed_route_marks_spans_as_errors(spans):
    client, fake, _ = spans
    for host in ("api.groq.com", "generativelanguage.googleapis.com", "openrouter.ai", "ollama.local"):
        fake.set(host, lambda b: httpx.Response(503, text="down"))
    r = ask(client, model="strong")
    assert r.status_code == 503
    by_name, _ = finished()
    assert by_name["route"].status.status_code == StatusCode.ERROR
    assert by_name["POST /v1/chat/completions"].status.status_code == StatusCode.ERROR


def test_incoming_traceparent_is_continued_and_other_paths_untraced(spans):
    client, _, _ = spans
    parent_trace = "4bf92f3577b34da6a3ce929d0e0e4736"
    r = ask(client, "hi", headers={"traceparent": f"00-{parent_trace}-00f067aa0ba902b7-01"})
    assert r.headers["x-trace-id"] == parent_trace
    EXPORTER.clear()
    client.get("/health")
    client.get("/metrics")
    assert EXPORTER.get_finished_spans() == ()


def test_prompts_are_not_recorded(spans):
    client, _, _ = spans
    ask(client, "SECRET-PROMPT-TEXT")
    for s in EXPORTER.get_finished_spans():
        for v in (s.attributes or {}).values():
            assert "SECRET-PROMPT-TEXT" not in str(v)



def test_latency_exemplar_links_metrics_to_the_trace(spans):
    client, _, _ = spans
    trace_id = ask(client, "hi").headers["x-trace-id"]
    om = client.get("/metrics", headers={"accept": "application/openmetrics-text; version=1.0.0"})
    assert om.headers["content-type"].startswith("application/openmetrics-text")
    assert f'trace_id="{trace_id}"' in om.text
    plain = client.get("/metrics")
    assert plain.headers["content-type"].startswith("text/plain") and "trace_id" not in plain.text


def test_streamed_request_is_traced(spans):
    from test_gateway import sse_body, stream_events

    client, fake, _ = spans
    fake.set("api.groq.com", lambda b: httpx.Response(200, text=sse_body(["he", "llo"])))
    r = ask(client, model="fast", stream=True)
    assert stream_events(r)[-1]["x_gateway"]["served_model"] == "fast"
    by_name, all_spans = finished()
    server = by_name["POST /v1/chat/completions"]
    assert r.headers["x-trace-id"] == format(server.context.trace_id, "032x")
    attempt = next(s for s in all_spans if s.kind == SpanKind.CLIENT)
    assert attempt.attributes["gateway.stream"] is True
    route = by_name["route"]
    assert route.attributes["gateway.stream"] is True
    assert "gen_ai.usage.input_tokens" not in route.attributes  # only known when the stream ends
