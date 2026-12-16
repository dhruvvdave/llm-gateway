"""End-to-end tests of the gateway with fake upstreams (httpx.MockTransport). No network, no keys."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from gateway.auth import AuthConfig
from gateway.config import load_settings
from gateway.main import create_app

ROOT = Path(__file__).parent.parent


def completion(content: str, prompt_tokens: int = 100, completion_tokens: int = 20) -> dict:
    return {
        "id": "x", "object": "chat.completion", "created": 0, "model": "upstream",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                  "total_tokens": prompt_tokens + completion_tokens},
    }


class FakeUpstreams:
    """Routes by host; each host has a queue of responses (or a default)."""

    def __init__(self):
        self.calls: list[tuple[str, str]] = []  # (host, upstream model)
        self.behaviour: dict[str, callable] = {}

    def set(self, host: str, fn):
        self.behaviour[host] = fn

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.calls.append((request.url.host, body["model"]))
        fn = self.behaviour.get(request.url.host, lambda b: httpx.Response(200, json=completion("ok")))
        return fn(body)


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("GROQ_API_KEY", "test")
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.local/v1")
    monkeypatch.setenv("GATEWAY_DB", str(tmp_path / "req.db"))
    monkeypatch.delenv("ROUTING_POLICY", raising=False)
    for var in ("GATEWAY_API_KEYS", "GATEWAY_REQUIRE_AUTH", "GATEWAY_RATE_LIMIT_RPM"):
        monkeypatch.delenv(var, raising=False)
    fake = FakeUpstreams()
    settings = load_settings(ROOT / "config/providers.yaml")
    settings.reliability["backoff_base_s"] = 0
    app = create_app(settings, transport=httpx.MockTransport(fake.handler))
    with TestClient(app) as client:
        yield client, fake, app


def ask(client, content="hello", **kw):
    headers = kw.pop("headers", {})
    body = {"model": "auto", "messages": [{"role": "user", "content": content}], **kw}
    return client.post("/v1/chat/completions", json=body, headers=headers)


def test_direct_model_and_shadow_cost(env):
    client, fake, _ = env
    r = ask(client, model="strong")
    assert r.status_code == 200
    gw = r.json()["x_gateway"]
    assert gw["served_model"] == "strong" and gw["provider"] == "gemini"
    # 100 in at $0.30/M + 20 out at $2.50/M
    assert gw["shadow_cost_usd"] == pytest.approx((100 * 0.30 + 20 * 2.50) / 1e6)
    assert fake.calls == [("generativelanguage.googleapis.com", "gemini-3.5-flash-lite")]


def test_unknown_model_404(env):
    client, _, _ = env
    assert ask(client, model="gpt-9").status_code == 404


def test_rules_policy_short_prompt_goes_local(env):
    client, fake, _ = env
    r = ask(client, "hi", headers={"x-routing-policy": "rules"})
    assert r.json()["x_gateway"]["served_model"] == "local-small"
    assert fake.calls[0][0] == "ollama.local"


def test_rules_policy_classify_task_goes_fast(env):
    client, _, _ = env
    r = ask(client, "x" * 2000, headers={"x-routing-policy": "rules", "x-task": "classify"})
    assert r.json()["x_gateway"]["served_model"] == "fast"


def test_fallback_on_server_error(env):
    client, fake, _ = env
    fake.set("generativelanguage.googleapis.com", lambda b: httpx.Response(500, text="boom"))
    r = ask(client, model="strong")
    gw = r.json()["x_gateway"]
    assert r.status_code == 200
    assert gw["served_model"] == "big-open"  # first fallback of strong
    assert gw["attempts"] == 4  # 3 tries on gemini (1 + 2 retries), then 1 on groq


def test_no_backoff_after_the_last_retry(env):
    client, fake, app = env
    waits = []

    async def sleep(s):
        waits.append(s)

    app.state.router.sleep = sleep
    app.state.router.backoff = 0.25
    fake.set("generativelanguage.googleapis.com", lambda b: httpx.Response(500, text="boom"))
    assert ask(client, model="strong").json()["x_gateway"]["served_model"] == "big-open"
    assert waits == [0.25, 0.5]  # between gemini's 3 tries; none before falling back to big-open


def test_429_skips_retries_and_cools_down(env):
    client, fake, app = env
    fake.set("generativelanguage.googleapis.com",
             lambda b: httpx.Response(429, text="slow down", headers={"retry-after": "60"}))
    r = ask(client, model="strong")
    assert r.json()["x_gateway"]["attempts"] == 2  # one 429, no retries, then fallback
    assert app.state.router.quotas["gemini"].core.snapshot()["cooldown_s"] > 0
    # While cooling down, gemini isn't even tried.
    fake.calls.clear()
    ask(client, "different prompt", model="strong")
    assert all(host != "generativelanguage.googleapis.com" for host, _ in fake.calls)


def test_client_error_is_not_retried(env):
    client, fake, _ = env
    fake.set("generativelanguage.googleapis.com", lambda b: httpx.Response(400, text="bad request"))
    r = ask(client, model="strong")
    assert r.json()["x_gateway"]["attempts"] == 2


def test_all_routes_fail_returns_503(env):
    client, fake, _ = env
    for host in ("generativelanguage.googleapis.com", "api.groq.com", "openrouter.ai", "ollama.local"):
        fake.set(host, lambda b: httpx.Response(503, text="down"))
    r = ask(client, model="strong")
    assert r.status_code == 503
    assert r.json()["error"]["type"] == "upstream_unavailable"


def test_cascade_escalates_on_low_confidence(env):
    client, fake, _ = env
    fake.set("api.groq.com", lambda b: httpx.Response(200, json=completion('{"category": "dining", "confidence": 0.4}')))
    fake.set("generativelanguage.googleapis.com",
             lambda b: httpx.Response(200, json=completion('{"category": "groceries", "confidence": 0.95}')))
    r = ask(client, "LOBLAWS", headers={"x-routing-policy": "cascade"})
    gw = r.json()["x_gateway"]
    assert gw["served_model"] == "strong"
    fast_cost = (100 * 0.17 + 20 * 0.36) / 1e6
    strong_cost = (100 * 0.30 + 20 * 2.50) / 1e6
    assert gw["shadow_cost_usd"] == pytest.approx(fast_cost + strong_cost)  # pays for both steps


def test_cascade_stops_when_confident(env):
    client, fake, _ = env
    fake.set("api.groq.com", lambda b: httpx.Response(200, json=completion('{"category": "dining", "confidence": 0.9}')))
    r = ask(client, "TIM HORTONS", headers={"x-routing-policy": "cascade"})
    assert r.json()["x_gateway"]["served_model"] == "fast"
    assert len(fake.calls) == 1


def test_cache_hit_for_deterministic_requests(env):
    client, fake, _ = env
    first = ask(client, "same", model="fast", temperature=0)
    second = ask(client, "same", model="fast", temperature=0)
    assert first.json()["x_gateway"]["cache_hit"] is False
    assert second.json()["x_gateway"]["cache_hit"] is True
    assert second.json()["x_gateway"]["shadow_cost_usd"] == 0
    assert len(fake.calls) == 1
    ask(client, "same", model="fast", temperature=0.8)  # sampling requests bypass the cache
    assert len(fake.calls) == 2


def test_missing_key_provider_is_skipped(env, monkeypatch):
    client, fake, _ = env
    monkeypatch.delenv("GEMINI_API_KEY")
    r = ask(client, model="strong")
    assert r.json()["x_gateway"]["served_model"] == "big-open"
    assert all(host != "generativelanguage.googleapis.com" for host, _ in fake.calls)


def sse_body(pieces, usage=None, done=True, extra=None):
    lines = [f'data: {json.dumps({"id": "u", "object": "chat.completion.chunk", "model": "upstream", "choices": [{"index": 0, "delta": {"content": p}, "finish_reason": None}]})}'
             for p in pieces]
    if extra:
        lines.append(f"data: {json.dumps(extra)}")
    if usage:
        lines.append(f'data: {json.dumps({"id": "u", "object": "chat.completion.chunk", "choices": [], "usage": usage})}')
    if done:
        lines.append("data: [DONE]")
    return "\n\n".join(lines) + "\n\n"


def stream_events(r) -> list:
    out = []
    for line in r.text.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            out.append(json.loads(line[6:]))
    return out


def test_streaming_relays_chunks_with_ttft_and_cost(env):
    client, fake, app = env
    sent = []
    usage = {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}
    fake.set("api.groq.com", lambda b: (sent.append(b), httpx.Response(
        200, text=sse_body(["Hel", "lo"], usage), headers={"content-type": "text/event-stream"}))[1])
    r = ask(client, model="fast", stream=True)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    assert r.text.rstrip().endswith("data: [DONE]")
    events = stream_events(r)
    text = "".join(c["delta"].get("content", "") for e in events for c in e.get("choices", []))
    assert text == "Hello"
    assert all(e["model"] == "fast" for e in events)
    gw = events[-1]["x_gateway"]
    assert gw["served_model"] == "fast" and gw["ttft_ms"] >= 0
    assert gw["shadow_cost_usd"] == pytest.approx((100 * 0.17 + 20 * 0.36) / 1e6)
    assert sent[0]["stream"] is True and sent[0]["stream_options"] == {"include_usage": True}
    client.get("/health")  # let the background log write run
    rows = app.state.log.query("SELECT status, ttft_ms, completion_tokens FROM requests")
    assert rows[0]["status"] == "ok" and rows[0]["ttft_ms"] is not None and rows[0]["completion_tokens"] == 20


def test_streaming_falls_back_before_first_byte(env):
    client, fake, _ = env
    fake.set("generativelanguage.googleapis.com", lambda b: httpx.Response(500, text="boom"))
    fake.set("api.groq.com", lambda b: httpx.Response(200, text=sse_body(["ok"])))
    r = ask(client, model="strong", stream=True)
    gw = stream_events(r)[-1]["x_gateway"]
    assert gw["served_model"] == "big-open"


def test_streaming_without_usage_estimates_tokens(env):
    client, fake, _ = env
    fake.set("api.groq.com", lambda b: httpx.Response(200, text=sse_body(["x" * 400])))
    gw = stream_events(ask(client, model="fast", stream=True))[-1]["x_gateway"]
    assert gw["shadow_cost_usd"] > 0


def test_streaming_upstream_error_event(env):
    client, fake, app = env
    fake.set("api.groq.com", lambda b: httpx.Response(
        200, text=sse_body(["par"], done=False, extra={"error": {"message": "overloaded"}})))
    events = stream_events(ask(client, model="fast", stream=True))
    assert events[-1]["error"]["type"] == "upstream_error"
    assert app.state.router.breakers["groq"].core.failures == 1


def test_streaming_corrects_quota_reservation(env):
    # A stream reserves prompt estimate + max_tokens when it opens; once usage arrives the minute's
    # token count must equal what the stream really used, not the reservation.
    client, fake, app = env
    fake.set("api.groq.com", lambda b: httpx.Response(
        200, text=sse_body(["ok"], usage={"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18})))
    stream_events(ask(client, model="fast", stream=True))
    assert app.state.router.quotas["groq"].core.snapshot()["tpm_used"] == 18


def test_streaming_cascade_replays_one_chunk(env):
    client, fake, _ = env
    fake.set("api.groq.com", lambda b: httpx.Response(200, json=completion('{"category": "dining", "confidence": 0.9}')))
    r = ask(client, "TIM HORTONS", stream=True, headers={"x-routing-policy": "cascade"})
    events = stream_events(r)
    assert events[0]["choices"][0]["delta"]["content"].startswith('{"category"')
    assert events[-1]["x_gateway"]["policy"] == "cascade"


def test_metrics_and_request_log(env):
    client, _, app = env
    ask(client, model="fast", headers={"x-run-tag": "t1"})
    text = client.get("/metrics").text
    assert "gateway_requests_total" in text and "gateway_shadow_cost_usd_total" in text
    rows = app.state.log.query("SELECT served_model, run_tag, status FROM requests")
    assert [tuple(r) for r in rows] == [("fast", "t1", "ok")]


def test_models_and_status_endpoints(env):
    client, _, _ = env
    ids = {m["id"] for m in client.get("/v1/models").json()["data"]}
    assert {"auto", "fast", "strong", "local-small"} <= ids
    status = client.get("/admin/status").json()
    assert status["providers"]["groq"]["breaker"] == "closed"


def test_cache_bypass_header(env):
    client, fake, _ = env
    ask(client, "same", model="fast", temperature=0)
    r = ask(client, "same", model="fast", temperature=0, headers={"x-cache": "bypass"})
    assert r.json()["x_gateway"]["cache_hit"] is False
    assert len(fake.calls) == 2


def test_cascade_does_not_rerun_a_model_it_fell_back_to(env):
    client, fake, _ = env
    # Step 1 (fast) and all its fallbacks fail, so the cascade moves to strong exactly once.
    fake.set("api.groq.com", lambda b: httpx.Response(500, text="down"))
    fake.set("ollama.local", lambda b: httpx.Response(500, text="down"))
    fake.set("openrouter.ai", lambda b: httpx.Response(500, text="down"))
    fake.set("generativelanguage.googleapis.com",
             lambda b: httpx.Response(200, json=completion('{"category": "rent", "confidence": 0.2}')))
    r = ask(client, "RENT", headers={"x-routing-policy": "cascade"})
    assert r.json()["x_gateway"]["served_model"] == "strong"
    gemini_calls = [c for c in fake.calls if c[0] == "generativelanguage.googleapis.com"]
    assert len(gemini_calls) == 1


@pytest.mark.parametrize("value", ["", "   ", "# https://console.groq.com/keys", "your-groq-key", "<key>"])
def test_blank_or_placeholder_key_counts_as_missing(env, monkeypatch, value):
    client, _, _ = env
    monkeypatch.setenv("GROQ_API_KEY", value)
    assert client.get("/admin/status").json()["providers"]["groq"]["configured"] is False


def test_timeout_fails_over_without_retrying(env):
    client, fake, _ = env

    def slow(body):
        raise httpx.ReadTimeout("slow")

    fake.set("generativelanguage.googleapis.com", slow)
    r = ask(client, model="strong")
    gw = r.json()["x_gateway"]
    assert gw["served_model"] == "big-open"
    assert gw["attempts"] == 2  # one timeout on gemini, no retry, then groq
    assert "timeout after" in gw["trace"][0]


def test_model_params_sent_upstream_and_client_can_override(env):
    client, fake, _ = env
    sent = []
    fake.set("generativelanguage.googleapis.com",
             lambda b: (sent.append(b), httpx.Response(200, json=completion("ok")))[1])
    ask(client, model="strong")
    ask(client, "other", model="strong", reasoning_effort="high")
    assert sent[0]["reasoning_effort"] == "low"
    assert sent[1]["reasoning_effort"] == "high"


def test_hidden_reasoning_tokens_count_as_output(env):
    client, fake, _ = env
    body = completion("ok", prompt_tokens=18, completion_tokens=26)
    body["usage"]["total_tokens"] = 215  # Gemini: thinking tokens only appear in the total
    fake.set("generativelanguage.googleapis.com", lambda b: httpx.Response(200, json=body))
    gw = ask(client, model="strong").json()["x_gateway"]
    assert gw["shadow_cost_usd"] == pytest.approx((18 * 0.30 + 197 * 2.50) / 1e6)


def test_ui_is_served(env):
    client, _, _ = env
    r = client.get("/", follow_redirects=False)
    assert r.status_code in (302, 307) and r.headers["location"] == "/ui/"
    page = client.get("/ui/")
    assert page.status_code == 200 and 'id="composer"' in page.text
    assert client.get("/ui/app.js").status_code == 200
    assert client.get("/ui/app.css").status_code == 200



def test_client_error_does_not_open_breaker(env):
    client, fake, _ = env
    # A provider rejecting one request's parameters says nothing about its health.
    fake.set("generativelanguage.googleapis.com", lambda b: httpx.Response(400, text="unsupported param"))
    for i in range(8):
        ask(client, f"q{i}", model="strong")
    status = client.get("/admin/status").json()
    assert status["providers"]["gemini"]["breaker"] == "closed"
    gemini_calls = [c for c in fake.calls if c[0] == "generativelanguage.googleapis.com"]
    assert len(gemini_calls) == 8  # one attempt each, no retries of a 400


def test_rate_limit_during_half_open_probe_does_not_stick_breaker(env):
    client, fake, app = env
    breaker = app.state.router.breakers["gemini"].core
    breaker.opened_at = breaker.clock() - 999  # open long enough ago that the next call is a probe
    fake.set("generativelanguage.googleapis.com",
             lambda b: httpx.Response(429, text="slow down", headers={"retry-after": "0"}))
    ask(client, model="strong")
    assert breaker.allow()  # the probe slot was released, so a later request can probe


def test_malformed_upstream_body_falls_back(env):
    client, fake, _ = env
    fake.set("generativelanguage.googleapis.com", lambda b: httpx.Response(200, text="<html>oops</html>"))
    r = ask(client, model="strong")
    assert r.status_code == 200
    assert r.json()["x_gateway"]["served_model"] == "big-open"


def test_validation_errors_are_openai_shaped(env):
    client, _, _ = env
    r = client.post("/v1/chat/completions", json={"model": "auto"})
    assert r.status_code == 400
    assert r.json()["error"]["type"] == "invalid_request_error"


KEY = "test-key-0123456789abcdef"


@pytest.fixture
def secured(monkeypatch, tmp_path):
    monkeypatch.setenv("GROQ_API_KEY", "test")
    monkeypatch.setenv("GATEWAY_DB", str(tmp_path / "req.db"))
    settings = load_settings(ROOT / "config/providers.yaml")
    app = create_app(settings, transport=httpx.MockTransport(FakeUpstreams().handler),
                     auth=AuthConfig(keys=[KEY], rate_limit_rpm=2, require=True))
    with TestClient(app) as client:
        yield client


def test_auth_required_on_api_and_admin(secured):
    client = secured
    assert ask(client, model="fast").status_code == 401
    assert ask(client, model="fast", headers={"authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/admin/status").status_code == 401
    assert client.get("/v1/models").json()["error"]["type"] == "authentication_error"
    assert ask(client, model="fast", headers={"authorization": f"Bearer {KEY}"}).status_code == 200
    assert client.get("/v1/models", headers={"x-api-key": KEY}).status_code == 200


def test_open_paths_stay_open_with_auth(secured):
    client = secured
    assert client.get("/health").status_code == 200
    assert client.get("/metrics").status_code == 200
    assert client.get("/ui/").status_code == 200


def test_per_key_rate_limit(secured):
    client = secured
    h = {"authorization": f"Bearer {KEY}"}
    assert [ask(client, f"q{i}", model="fast", headers=h).status_code for i in range(3)] == [200, 200, 429]
    r = ask(client, "q", model="fast", headers=h)
    assert r.json()["error"]["type"] == "rate_limit_error" and int(r.headers["retry-after"]) > 0
    assert client.get("/v1/models", headers=h).status_code == 200  # only chat calls count


def test_require_auth_refuses_to_start_open():
    with pytest.raises(RuntimeError):
        AuthConfig(keys=[], require=True).validate()
    with pytest.raises(RuntimeError):
        AuthConfig(keys=["short"], require=True).validate()


def test_empty_base_url_turns_provider_off(monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "")
    settings = load_settings(ROOT / "config/providers.yaml")
    assert settings.providers["ollama"].configured is False


def test_streaming_works_behind_auth(secured):
    r = ask(secured, model="fast", stream=True, headers={"authorization": f"Bearer {KEY}"})
    assert r.status_code == 200 and r.text.rstrip().endswith("data: [DONE]")


# ---------- reasoning budget ----------


def capture(store: list, content: str, finish_reason: str = "stop"):
    def handler(body):
        store.append(body)
        resp = completion(content)
        resp["choices"][0]["finish_reason"] = finish_reason
        return httpx.Response(200, json=resp)
    return handler


def test_reasoning_budget_header_raises_only_the_reasoning_models_cap(env):
    client, fake, _ = env
    groq, gemini = [], []
    # The fast answer is cut off, so the cascade escalates to strong (gemini, no reasoning_budget key).
    fake.set("api.groq.com", capture(groq, "", finish_reason="length"))
    fake.set("generativelanguage.googleapis.com", capture(gemini, '{"category": "rent", "confidence": 0.95}'))
    r = ask(client, "RENT", max_tokens=40, headers={"x-routing-policy": "cascade", "x-reasoning-budget": "200"})
    assert r.status_code == 200
    assert groq[0]["max_tokens"] == 240
    assert gemini[0]["max_tokens"] == 40
    assert "_reasoning_budget" not in groq[0]
    trace = r.json()["x_gateway"]["trace"]
    assert "reasoning_budget:fast=+200" in trace
    assert "truncated:fast" in trace


def test_reasoning_budget_defaults_to_config_and_zero_is_off(env):
    client, fake, app = env
    groq = []
    fake.set("api.groq.com", capture(groq, '{"category": "rent", "confidence": 0.95}'))
    ask(client, "a", model="fast", max_tokens=40)
    assert groq[-1]["max_tokens"] == 40  # FAST_REASONING_BUDGET unset: off
    app.state.router.s.models["fast"].reasoning_budget = 100
    ask(client, "b", model="fast", max_tokens=40)
    assert groq[-1]["max_tokens"] == 140
    ask(client, "c", model="fast", max_tokens=40, headers={"x-reasoning-budget": "0"})
    assert groq[-1]["max_tokens"] == 40  # the header overrides the config


def test_reasoning_budget_header_is_validated(env):
    client, _, _ = env
    for bad in ("-1", "lots", "100000"):
        r = ask(client, "x", model="fast", headers={"x-reasoning-budget": bad})
        assert r.status_code == 400, bad


def test_cascade_escalates_long_answers_when_configured(env):
    client, fake, app = env
    long_ok = completion('{"category": "rent", "confidence": 0.95}', completion_tokens=90)
    fake.set("api.groq.com", lambda b: httpx.Response(200, json=long_ok))
    r = ask(client, "RENT", headers={"x-routing-policy": "cascade"})
    assert r.json()["x_gateway"]["served_model"] == "fast"  # off by default
    app.state.router.s.routing["cascade"]["escalate_above_tokens"] = 60
    r = ask(client, "RENT 2", headers={"x-routing-policy": "cascade"})
    gw = r.json()["x_gateway"]
    assert gw["served_model"] == "strong"
    assert "long_answer:fast:90>60" in gw["trace"]


def test_mock_config_loads_with_and_without_the_reasoner(monkeypatch):
    monkeypatch.delenv("MOCK_CASCADE_FIRST", raising=False)
    monkeypatch.delenv("MOCK_REASONING_BUDGET", raising=False)
    s = load_settings(ROOT / "config/mock.yaml")
    assert s.routing["cascade"]["steps"] == ["mock-small", "mock-large"]
    assert s.models["mock-reasoner"].reasoning_budget == 0
    monkeypatch.setenv("MOCK_CASCADE_FIRST", "mock-reasoner")
    monkeypatch.setenv("MOCK_REASONING_BUDGET", "150")
    s = load_settings(ROOT / "config/mock.yaml")
    assert s.routing["cascade"]["steps"] == ["mock-reasoner", "mock-large"]
    assert s.models["mock-reasoner"].reasoning_budget == 150


def test_streaming_applies_reasoning_budget(env):
    client, fake, _ = env
    sent = []

    def handler(body):
        sent.append(body)
        return httpx.Response(200, text=sse_body(["ok"]))
    fake.set("api.groq.com", handler)
    r = ask(client, model="fast", stream=True, max_tokens=40, headers={"x-reasoning-budget": "200"})
    assert sent[0]["max_tokens"] == 240 and sent[0]["stream"] is True
    assert "reasoning_budget:fast=+200" in stream_events(r)[-1]["x_gateway"]["trace"]


def test_cached_prompt_tokens_are_charged_at_the_cached_price(env):
    client, fake, _ = env
    body = completion("ok", prompt_tokens=1000, completion_tokens=20)
    body["usage"]["prompt_tokens_details"] = {"cached_tokens": 896}
    fake.set("api.groq.com", lambda b: httpx.Response(200, json=body))
    gw = ask(client, "q", model="fast").json()["x_gateway"]
    assert gw["shadow_cost_usd"] == pytest.approx((104 * 0.17 + 896 * 0.09 + 20 * 0.36) / 1e6)


def test_streamed_cached_tokens_are_charged_at_the_cached_price(env):
    client, fake, _ = env
    usage = {"prompt_tokens": 1000, "completion_tokens": 20, "total_tokens": 1020,
             "prompt_tokens_details": {"cached_tokens": 896}}
    fake.set("api.groq.com", lambda b: httpx.Response(
        200, text=sse_body(["o", "k"], usage), headers={"content-type": "text/event-stream"}))
    events = stream_events(ask(client, "q", model="fast", stream=True))
    assert events[-1]["x_gateway"]["shadow_cost_usd"] == pytest.approx((104 * 0.17 + 896 * 0.09 + 20 * 0.36) / 1e6)


def test_max_cost_skips_models_that_could_cost_more(env):
    client, fake, _ = env
    # strong's worst case for a short prompt and max_tokens 100: ~100 * $2.50/M = $0.00025; big-open's ~$0.00006
    r = ask(client, model="strong", max_tokens=100, headers={"x-max-cost-usd": "0.0001"})
    gw = r.json()["x_gateway"]
    assert r.status_code == 200 and gw["served_model"] == "big-open"
    assert any("cost cap" in t for t in gw["trace"])
    assert ("generativelanguage.googleapis.com", "gemini-3.5-flash-lite") not in fake.calls


def test_max_cost_nothing_fits(env):
    client, _, _ = env
    r = ask(client, model="strong", max_tokens=100, headers={"x-max-cost-usd": "0"})
    assert r.status_code == 400 and r.json()["error"]["type"] == "cost_cap_exceeded"
    assert ask(client, headers={"x-max-cost-usd": "cheap"}).status_code == 400


def test_max_cost_covers_the_whole_cascade(env):
    client, fake, _ = env
    fake.set("api.groq.com", lambda b: httpx.Response(200, json=completion('{"category": "x", "confidence": 0.2}')))
    # fast costs ~$0.000024 here; strong's worst case (~$0.00025) fits a $0.00027 cap alone, not after fast,
    # so the escalation goes down strong's fallback chain to big-open, which fits
    r = ask(client, max_tokens=100, headers={"x-routing-policy": "cascade", "x-max-cost-usd": "0.00027"})
    gw = r.json()["x_gateway"]
    assert gw["served_model"] == "big-open" and any(t.startswith("strong:") and "cost cap" in t for t in gw["trace"])
    assert gw["shadow_cost_usd"] <= 0.00027


def test_low_priority_leaves_the_reserve(env):
    client, _, app = env
    router = app.state.router
    router.s.providers["groq"].reserve = 0.5
    from gateway.state import LocalState
    router.quotas["groq"] = LocalState().quota("groq", None, 4, None)
    low = {"x-priority": "low"}
    served = [ask(client, f"l{i}", model="fast", headers=low).json()["x_gateway"]["served_model"] for i in range(3)]
    assert served == ["fast", "fast", "local-small"]  # the third low request is kept off Groq's reserve
    assert ask(client, "n", model="fast").json()["x_gateway"]["served_model"] == "fast"
    assert ask(client, "bad", headers={"x-priority": "urgent"}).status_code == 400


def test_developer_role_sent_as_system(env):
    client, fake, _ = env
    sent = []
    fake.set("generativelanguage.googleapis.com", lambda b: (sent.append(b["messages"]), httpx.Response(200, json=completion("ok")))[1])
    r = client.post("/v1/chat/completions", json={"model": "strong", "messages": [
        {"role": "developer", "content": "Answer in one word."}, {"role": "user", "content": "hi"}]})
    assert r.status_code == 200
    assert [m["role"] for m in sent[0]] == ["system", "user"]


def test_long_prompt_skips_small_context_model(env):
    client, fake, _ = env
    long = "word " * 4000  # ~5,000 tokens: over local-small's 4k context
    r = client.post("/v1/chat/completions", json={"model": "local-small", "messages": [{"role": "user", "content": long}]})
    assert r.status_code == 200
    gw = r.json()["x_gateway"]
    assert gw["served_model"] == "fast"
    assert all(host != "ollama.local" for host, _ in fake.calls)


def test_short_prompt_still_goes_local(env):
    client, _, _ = env
    r = client.post("/v1/chat/completions", json={"model": "local-small", "messages": [{"role": "user", "content": "hi"}]})
    assert r.json()["x_gateway"]["served_model"] == "local-small"


def test_prompt_too_long_for_every_model_is_400(env):
    client, _, app = env
    for m in app.state.router.s.models.values():
        m.context = 1000
    r = client.post("/v1/chat/completions", json={"model": "strong", "messages": [{"role": "user", "content": "word " * 2000}]})
    assert r.status_code == 400
    assert r.json()["error"]["type"] == "context_length_exceeded"


def test_oversized_body_refused_before_parsing(env, monkeypatch):
    client, fake, _ = env
    big = {"model": "strong", "messages": [{"role": "user", "content": "x" * (5 * 1024 * 1024)}]}
    r = client.post("/v1/chat/completions", json=big)
    assert r.status_code == 413 and r.json()["error"]["type"] == "request_too_large"
    assert fake.calls == []


def test_oversized_chunked_body_refused(env):
    client, fake, _ = env

    def chunks():
        yield b'{"model": "strong", "messages": [{"role": "user", "content": "'
        for _ in range(80):
            yield b"x" * 65536
        yield b'"}]}'

    r = client.post("/v1/chat/completions", content=chunks(), headers={"content-type": "application/json"})
    assert r.status_code == 413
    assert fake.calls == []


def test_baseline_cost_counts_what_strong_would_have_cost(env):
    client, _, _ = env
    from gateway import metrics

    def value(policy):
        return metrics.BASELINE_COST.labels(policy)._value.get()

    before = value("direct")
    r = client.post("/v1/chat/completions", json={"model": "local-small", "messages": [{"role": "user", "content": "hi"}]})
    assert r.json()["x_gateway"]["shadow_cost_usd"] == 0  # local is free
    # The fake upstream reports 100 prompt + 20 completion tokens; at strong's $0.30 / $2.50 per 1M:
    assert value("direct") - before == pytest.approx((100 * 0.30 + 20 * 2.50) / 1e6)


def test_cascade_escalates_past_a_weaker_fallback(env):
    client, fake, _ = env
    sure = completion('{"category": "rent", "confidence": 0.95}')
    fake.set("api.groq.com", lambda b: httpx.Response(429, text="tokens per day", headers={"retry-after": "60"}))
    fake.set("ollama.local", lambda b: httpx.Response(200, json=sure))
    fake.set("generativelanguage.googleapis.com", lambda b: httpx.Response(200, json=sure))
    r = ask(client, "RENT", headers={"x-routing-policy": "cascade"})
    gw = r.json()["x_gateway"]
    assert gw["served_model"] == "strong"
    assert "weaker_fallback:local-small<fast" in gw["trace"]


def test_cascade_can_be_told_to_trust_a_weaker_fallback(env):
    client, fake, app = env
    app.state.router.s.routing["cascade"]["trust_weaker_fallback"] = True
    sure = completion('{"category": "rent", "confidence": 0.95}')
    fake.set("api.groq.com", lambda b: httpx.Response(429, text="tokens per day", headers={"retry-after": "60"}))
    fake.set("ollama.local", lambda b: httpx.Response(200, json=sure))
    r = ask(client, "RENT 2", headers={"x-routing-policy": "cascade"})
    assert r.json()["x_gateway"]["served_model"] == "local-small"
