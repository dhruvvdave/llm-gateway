"""Per-key daily spend budgets in shadow dollars (GATEWAY_KEY_DAILY_BUDGET_USD)."""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient
from test_gateway import ROOT, FakeUpstreams, ask
from test_state import Clock

from gateway.auth import AuthConfig
from gateway.config import load_settings
from gateway.main import create_app
from gateway.state import LocalState

KEY_A, KEY_B = "budget-key-a-0123456789", "budget-key-b-0123456789"
COST = (100 * 0.17 + 20 * 0.36) / 1e6  # one fake answer from `fast`: 100 tokens in, 20 out


@pytest.fixture
def make_client(monkeypatch, tmp_path):
    monkeypatch.setenv("GROQ_API_KEY", "test")
    monkeypatch.setenv("GATEWAY_DB", str(tmp_path / "req.db"))
    clients = []

    def make(keys, budget, clock=None):
        settings = load_settings(ROOT / "config/providers.yaml")
        app = create_app(settings, transport=httpx.MockTransport(FakeUpstreams().handler),
                         auth=AuthConfig(keys=keys, daily_budget_usd=budget), state=LocalState(clock))
        c = TestClient(app)
        c.__enter__()
        clients.append(c)
        return c

    yield make
    for c in clients:
        c.__exit__(None, None, None)


def test_key_is_refused_once_over_budget(make_client):
    client = make_client([KEY_A, KEY_B], budget=4.5 * COST)
    a, b = {"authorization": f"Bearer {KEY_A}"}, {"authorization": f"Bearer {KEY_B}"}
    codes = [ask(client, f"q{i}", model="fast", headers=a).status_code for i in range(6)]
    assert codes == [200] * 5 + [429]  # the 5th starts under budget and overshoots by its own cost
    r = ask(client, "again", model="fast", headers=a)
    assert r.json()["error"]["type"] == "budget_exceeded" and int(r.headers["retry-after"]) > 0
    assert ask(client, "other key", model="fast", headers=b).status_code == 200  # budgets are per key
    assert client.get("/v1/models", headers=a).status_code == 200  # only chat calls are budgeted


def test_remaining_budget_header(make_client):
    client = make_client([KEY_A], budget=1.0)
    r = ask(client, "q", model="fast", headers={"x-api-key": KEY_A})
    assert float(r.headers["x-gateway-budget-remaining-usd"]) == pytest.approx(1.0 - COST, abs=1e-6)


def test_cache_hits_are_free(make_client):
    client = make_client([KEY_A], budget=1.5 * COST)
    h = {"x-api-key": KEY_A}
    assert [ask(client, "same", model="fast", headers=h).status_code for _ in range(5)] == [200] * 5


def test_budget_resets_at_utc_midnight(make_client):
    clock = Clock(86_400 * 20_000 + 86_000)  # 400 s before 00:00 UTC
    client = make_client([KEY_A], budget=COST / 2, clock=clock)
    h = {"x-api-key": KEY_A}
    assert ask(client, "q1", model="fast", headers=h).status_code == 200
    r = ask(client, "q2", model="fast", headers=h)
    assert r.status_code == 429 and int(r.headers["retry-after"]) == 401
    clock.t += 400
    assert ask(client, "q3", model="fast", headers=h).status_code == 200


def test_without_keys_everyone_shares_one_budget(make_client):
    client = make_client([], budget=COST / 2)
    assert ask(client, "q1", model="fast").status_code == 200
    assert ask(client, "q2", model="fast").status_code == 429


def test_no_budget_no_header(make_client):
    client = make_client([KEY_A], budget=0)
    r = ask(client, "q", model="fast", headers={"x-api-key": KEY_A})
    assert r.status_code == 200 and "x-gateway-budget-remaining-usd" not in r.headers


def test_negative_budget_refused():
    with pytest.raises(RuntimeError):
        AuthConfig(daily_budget_usd=-1).validate()


def test_usage_per_key(make_client):
    client = make_client([KEY_A, KEY_B], budget=1.0)
    for i in range(3):
        ask(client, f"a{i}", model="fast", headers={"x-api-key": KEY_A})
    ask(client, "b0", model="fast", headers={"x-api-key": KEY_B})
    ask(client, "a0", model="fast", headers={"x-api-key": KEY_A})  # a cache hit
    client.get("/health")
    r = client.get("/admin/usage", headers={"x-api-key": KEY_A})
    keys = {row["key_id"]: row for row in r.json()["keys"]}
    from gateway.auth import key_id
    a, b = keys[key_id(KEY_A)], keys[key_id(KEY_B)]
    assert (a["requests"], a["cache_hits"], b["requests"]) == (4, 1, 1)
    assert a["shadow_cost_usd"] == pytest.approx(3 * COST, abs=1e-6)
    assert a["spent_today_usd"] == pytest.approx(3 * COST, abs=1e-6)
    assert a["budget_left_usd"] == pytest.approx(1 - 3 * COST, abs=1e-6)
    assert client.get("/admin/usage?hours=0", headers={"x-api-key": KEY_A}).status_code == 400
    assert client.get("/admin/usage").status_code == 401


def test_old_request_log_gets_key_column(tmp_path):
    import sqlite3

    from gateway.storage import RequestLog

    db = tmp_path / "old.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE requests (id INTEGER PRIMARY KEY, ts REAL, policy TEXT, requested_model TEXT, "
                 "served_model TEXT, provider TEXT, status TEXT, attempts INTEGER, cache_hit INTEGER, "
                 "latency_ms REAL, prompt_tokens INTEGER, completion_tokens INTEGER, shadow_cost_usd REAL, "
                 "run_tag TEXT, error TEXT)")
    conn.execute("INSERT INTO requests VALUES (1, 1e10, 'rules', 'auto', 'fast', 'groq', 'ok', 1, 0, 5, 1, 1, 0.5, "
                 "NULL, NULL)")
    conn.commit()
    conn.close()
    log = RequestLog(str(db))
    assert log.usage(0)[0]["key_id"] == "open"
    log.close()


def test_budget_downgrade(monkeypatch, tmp_path):
    monkeypatch.setenv("GROQ_API_KEY", "test")
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setenv("GATEWAY_DB", str(tmp_path / "req.db"))
    strong = (100 * 0.30 + 20 * 2.50) / 1e6
    app = create_app(load_settings(ROOT / "config/providers.yaml"),
                     transport=httpx.MockTransport(FakeUpstreams().handler),
                     auth=AuthConfig(keys=[KEY_A], daily_budget_usd=10 * strong, downgrade_at=0.5),
                     state=LocalState())
    h = {"x-api-key": KEY_A, "x-routing-policy": "fixed"}
    with TestClient(app) as client:
        got = []
        for i in range(8):
            r = ask(client, f"q{i}", headers=h)
            got.append((r.json()["x_gateway"]["served_model"], r.json()["x_gateway"]["policy"]))
        explicit = ask(client, "named", model="strong", headers={"x-api-key": KEY_A})
    assert got[:5] == [("strong", "fixed")] * 5
    assert got[5:] == [("local-small", "budget")] * 3  # past half the budget: the free local model
    assert explicit.json()["x_gateway"]["served_model"] == "strong"  # a named model is honoured


def test_downgrade_threshold_validated():
    with pytest.raises(RuntimeError):
        AuthConfig(daily_budget_usd=1, downgrade_at=1.5).validate()
