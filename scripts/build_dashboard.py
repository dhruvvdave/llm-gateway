"""Regenerate deploy/grafana/dashboards/gateway.json. Edit panels here, not in the JSON."""

import json
from pathlib import Path

PANELS = [
    # (title, type, unit, [(expr, legend)], width)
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
    ("Cache hit ratio", "stat", "percentunit",
     [('sum(rate(gateway_cache_total{result="hit"}[5m])) / clamp_min(sum(rate(gateway_cache_total[5m])), 1e-9)', "hit ratio")], 6),
    ("Upstream errors by kind", "timeseries", "short",
     [("sum by (provider, kind) (increase(gateway_upstream_errors_total[1m]))", "{{provider}} {{kind}}")], 12),
    ("Fallbacks and cascade escalations", "timeseries", "short",
     [("sum by (from_model, to_model) (increase(gateway_fallbacks_total[1m]))", "fallback {{from_model}}→{{to_model}}"),
      ("sum by (from_model, to_model) (increase(gateway_cascade_escalations_total[1m]))", "escalate {{from_model}}→{{to_model}}")], 12),
    ("Circuit breakers open", "stat", "short",
     [("max by (provider) (gateway_breaker_open)", "{{provider}}")], 12),
    ("Quota skips (429s avoided)", "timeseries", "short",
     [("sum by (provider) (increase(gateway_quota_skips_total[5m]))", "{{provider}}")], 12),
]


def build() -> dict:
    panels, x, y = [], 0, 0
    for i, (title, kind, unit, targets, w) in enumerate(PANELS):
        if x + w > 24:
            x, y = 0, y + 8
        panels.append({
            "id": i + 1, "title": title, "type": kind,
            "datasource": {"type": "prometheus", "uid": "prometheus"},
            "gridPos": {"x": x, "y": y, "w": w, "h": 8},
            "fieldConfig": {"defaults": {"unit": unit}, "overrides": []},
            "targets": [{"expr": e, "legendFormat": leg, "refId": chr(65 + j)} for j, (e, leg) in enumerate(targets)],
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
