"""Regenerate deploy/grafana/dashboards/gateway.json. Edit panels here, not in the JSON."""

import json
from pathlib import Path

PANELS = [
    # (title, type, unit, [(expr, legend)], width); a TraceQL query (from Tempo) when the title is in TRACE_PANELS
    ("Requests / s by model", "timeseries", "reqps",
     [('sum by (model) (rate(gateway_requests_total{status="ok"}[1m]))', "{{model}}")], 12),
    ("Error rate", "timeseries", "percentunit",
     [('sum(rate(gateway_requests_total{status="error"}[1m])) / clamp_min(sum(rate(gateway_requests_total[1m])), 1e-9)', "errors")], 12),
    ("Latency p50 / p95 / p99", "timeseries", "s",
     [(f"histogram_quantile({q}, sum by (le) (rate(gateway_request_latency_seconds_bucket[1m])))", f"p{int(q*100)}")
      for q in (0.5, 0.95, 0.99)], 12),
    ("Time to first token p50 / p95 (streamed)", "timeseries", "s",
     [(f"histogram_quantile({q}, sum by (le) (rate(gateway_ttft_seconds_bucket[1m])))", f"p{int(q*100)}")
      for q in (0.5, 0.95)], 12),
    ("p95 latency by provider (upstream calls)", "timeseries", "s",
     [("histogram_quantile(0.95, sum by (le, provider) (rate(gateway_upstream_latency_seconds_bucket[1m])))", "{{provider}}")], 12),
    ("Shadow cost (USD / hour, at paid prices)", "timeseries", "currencyUSD",
     [("sum by (model) (rate(gateway_shadow_cost_usd_total[5m])) * 3600", "{{model}}")], 12),
    ("Shadow cost per 1k requests", "stat", "currencyUSD",
     [("sum(increase(gateway_shadow_cost_usd_total[1h])) / clamp_min(sum(increase(gateway_requests_total{status=\"ok\"}[1h])), 1) * 1000", "per 1k")], 6),
    ("Saved vs the baseline model (24 h)", "stat", "percentunit",
     [("1 - sum(increase(gateway_shadow_cost_usd_total[24h])) / clamp_min(sum(increase(gateway_baseline_cost_usd_total[24h])), 1e-12)", "saved")], 6),
    ("Cache hit ratio", "stat", "percentunit",
     [('sum(rate(gateway_cache_total{result=~"hit|coalesced"}[5m])) / clamp_min(sum(rate(gateway_cache_total[5m])), 1e-9)', "hit ratio")], 6),
    ("Upstream errors by kind", "timeseries", "short",
     [("sum by (provider, kind) (increase(gateway_upstream_errors_total[1m]))", "{{provider}} {{kind}}")], 12),
    ("Fallbacks, cascade escalations and hedges", "timeseries", "short",
     [("sum by (from_model, to_model) (increase(gateway_fallbacks_total[1m]))", "fallback {{from_model}}→{{to_model}}"),
      ("sum by (from_model, to_model) (increase(gateway_cascade_escalations_total[1m]))", "escalate {{from_model}}→{{to_model}}"),
      ("sum by (model, hedge_model, winner) (increase(gateway_hedges_total[1m]))", "hedge {{model}}→{{hedge_model}}, {{winner}} won")], 12),
    ("Circuit breakers open", "stat", "short",
     [("max by (provider) (gateway_breaker_open)", "{{provider}}")], 12),
    ("Quota skips (429s avoided) and busy providers", "timeseries", "short",
     [("sum by (provider) (increase(gateway_quota_skips_total[5m]))", "{{provider}} near quota"),
      ("sum by (provider) (increase(gateway_provider_busy_total[5m]))", "{{provider}} busy"),
      ("sum by (provider) (increase(gateway_retry_budget_exhausted_total[5m]))", "{{provider}} retry budget spent")], 12),
    ("Refused or timed out", "timeseries", "short",
     [("sum(increase(gateway_auth_failures_total[5m]))", "bad key"),
      ("sum(increase(gateway_client_rate_limited_total[5m]))", "key rate limit"),
      ("sum(increase(gateway_client_over_budget_total[5m]))", "key over budget"),
      ("sum(increase(gateway_deadline_exceeded_total[5m]))", "deadline (504)")], 12),
    ("Identifiers redacted", "timeseries", "short",
     [("sum by (kind) (increase(gateway_redactions_total[5m]))", "{{kind}}")], 12),
    # Traces need the `tracing` compose profile and OTEL_EXPORTER_OTLP_ENDPOINT; otherwise these stay empty.
    ("Failed requests (traces)", "table", "short",
     [('{resource.service.name=~"llm-gateway.*" && kind=server && status=error}', "")], 12),
    ("Slow requests over 3 s (traces)", "table", "short",
     [('{resource.service.name=~"llm-gateway.*" && kind=server && duration > 3s}', "")], 12),
]
TRACE_PANELS = {"Failed requests (traces)", "Slow requests over 3 s (traces)"}
# Latency points carry trace ids (Prometheus exemplars): hovering one links to its trace in Tempo.
EXEMPLAR_PANELS = {"Latency p50 / p95 / p99", "Time to first token p50 / p95 (streamed)"}


def targets(title: str, queries) -> list[dict]:
    if title in TRACE_PANELS:
        return [{"datasource": {"type": "tempo", "uid": "tempo"}, "queryType": "traceql", "query": q,
                 "limit": 20, "tableType": "traces", "refId": chr(65 + j)} for j, (q, _) in enumerate(queries)]
    return [{"expr": e, "legendFormat": leg, "refId": chr(65 + j), "exemplar": title in EXEMPLAR_PANELS}
            for j, (e, leg) in enumerate(queries)]


def build() -> dict:
    panels, x, y = [], 0, 0
    for i, (title, kind, unit, queries, w) in enumerate(PANELS):
        if x + w > 24:
            x, y = 0, y + 8
        panels.append({
            "id": i + 1, "title": title, "type": kind,
            "datasource": {"type": "tempo", "uid": "tempo"} if title in TRACE_PANELS
            else {"type": "prometheus", "uid": "prometheus"},
            "gridPos": {"x": x, "y": y, "w": w, "h": 8},
            "fieldConfig": {"defaults": {"unit": unit}, "overrides": []},
            "targets": targets(title, queries),
        })
        x += w
    return {
        "uid": "llm-gateway", "title": "LLM Gateway", "schemaVersion": 39, "version": 1,
        "refresh": "10s", "time": {"from": "now-30m", "to": "now"}, "panels": panels,
    }


if __name__ == "__main__":
    out = Path(__file__).parent.parent / "deploy/grafana/dashboards/gateway.json"
    out.write_text(json.dumps(build(), indent=2) + "\n")
    print(f"wrote {out}")
