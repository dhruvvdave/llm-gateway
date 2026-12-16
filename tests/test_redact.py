"""Redaction of identifiers before prompts leave the gateway (gateway/redact.py)."""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi.testclient import TestClient
from test_gateway import ROOT, FakeUpstreams, ask, completion, sse_body, stream_events

from gateway.config import load_settings
from gateway.main import create_app
from gateway.redact import Redaction, StreamRestorer, iban_ok, luhn_ok, redact_messages, restore_body


@pytest.mark.parametrize("text,kind", [
    ("card 4111 1111 1111 1111 declined", "CARD"),
    ("card 5500-0000-0000-0004", "CARD"),
    ("amex 378282246310005", "CARD"),
    ("write to jane.doe+bank@example.co.uk", "EMAIL"),
    ("call (416) 555-0199", "PHONE"),
    ("call +1 647.555.0123", "PHONE"),
    ("SIN 130 692 544", "SIN"),
    ("SSN 123-45-6789", "SSN"),
    ("IBAN GB82 WEST 1234 5698 7654 32", "IBAN"),
    ("IBAN DE89370400440532013000", "IBAN"),
])
def test_finds(text, kind):
    r = Redaction()
    out = r.mask(text)
    assert f"[{kind}_1]" in out and r.counts == {kind: 1}
    assert r.restore(out) == text


@pytest.mark.parametrize("text", [
    "LOBLAWS #1123 -$86.12",
    "TFR TO SAVINGS 4821 -$1,200.00 on 2026-12-01",
    "card 4111 1111 1111 1112",  # fails Luhn
    "SSN 666-12-3456",  # never issued
    "SIN 046 454 286",  # starts with 0: not assigned
    "IBAN GB82 WEST 1234 5698 7654 33",  # bad check digits
    "order 1234567890123 ref",  # 13 digits, fails Luhn
    "PAYROLL DEPOSIT QUEEN INC +$526.20",
    "version 1.2.3, port 8000, at 10:30",
    "already [CARD_1] here",
])
def test_leaves_alone(text):
    r = Redaction()
    assert r.mask(text) == text and r.total == 0


def test_same_value_same_placeholder_and_distinct_values_numbered():
    r = Redaction()
    out = r.mask("from 4111 1111 1111 1111 to 5500 0000 0000 0004, again 4111-1111-1111-1111")
    assert out == "from [CARD_1] to [CARD_2], again [CARD_1]"


def test_checksums():
    assert luhn_ok("4111111111111111") and not luhn_ok("4111111111111112")
    assert iban_ok("GB82WEST12345698765432") and not iban_ok("GB82WEST12345698765433")


def test_messages_with_parts_and_restore_body():
    msgs = [{"role": "system", "content": "be brief"},
            {"role": "user", "content": [{"type": "text", "text": "mail a@b.io"}, {"type": "image_url", "image_url": {}}]}]
    out, r = redact_messages(msgs)
    assert out[1]["content"][0]["text"] == "mail [EMAIL_1]" and msgs[1]["content"][0]["text"] == "mail a@b.io"
    body = {"choices": [{"message": {"role": "assistant", "content": "sent to [EMAIL_1]"}}]}
    assert restore_body(body, r)["choices"][0]["message"]["content"] == "sent to a@b.io"


def test_stream_restorer_handles_split_placeholders():
    r = Redaction()
    r.mask("a@b.io")
    s = StreamRestorer(r)
    pieces = ["Sent to [EM", "AIL_", "1] ok [", "note]", " end ["]
    out = "".join(s.feed(p) for p in pieces) + s.flush()
    assert out == "Sent to a@b.io ok [note] end ["


@pytest.fixture
def redacting(monkeypatch, tmp_path):
    monkeypatch.setenv("GROQ_API_KEY", "test")
    monkeypatch.setenv("GATEWAY_DB", str(tmp_path / "req.db"))
    monkeypatch.setenv("GATEWAY_REDACT", "true")
    fake = FakeUpstreams()
    app = create_app(load_settings(ROOT / "config/providers.yaml"), transport=httpx.MockTransport(fake.handler))
    with TestClient(app) as client:
        yield client, fake


def echo(b):
    return httpx.Response(200, json=completion("You said: " + b["messages"][-1]["content"]))


def test_provider_never_sees_the_card_and_client_gets_it_back(redacting):
    client, fake = redacting
    seen = []
    fake.set("api.groq.com", lambda b: (seen.append(json.dumps(b)), echo(b))[1])
    r = ask(client, "Is 4111 1111 1111 1111 mine? mail jane@example.com", model="fast")
    assert "4111" not in seen[0] and "jane@" not in seen[0] and "[CARD_1]" in seen[0]
    body = r.json()
    assert body["choices"][0]["message"]["content"] == "You said: Is 4111 1111 1111 1111 mine? mail jane@example.com"
    assert body["x_gateway"]["redacted"] == {"EMAIL": 1, "CARD": 1}


def test_streamed_answers_are_restored(redacting):
    client, fake = redacting
    fake.set("api.groq.com", lambda b: httpx.Response(
        200, text=sse_body(["card [CA", "RD_1] ok"]), headers={"content-type": "text/event-stream"}))
    r = ask(client, "check 4111 1111 1111 1111", model="fast", stream=True)
    text = "".join(c["delta"].get("content", "") for e in stream_events(r) for c in e.get("choices", []))
    assert text == "card 4111 1111 1111 1111 ok"


def test_off_by_default(monkeypatch, tmp_path):
    monkeypatch.setenv("GROQ_API_KEY", "test")
    monkeypatch.setenv("GATEWAY_DB", str(tmp_path / "req.db"))
    monkeypatch.delenv("GATEWAY_REDACT", raising=False)
    fake = FakeUpstreams()
    seen = []
    fake.set("api.groq.com", lambda b: (seen.append(json.dumps(b)), echo(b))[1])
    app = create_app(load_settings(ROOT / "config/providers.yaml"), transport=httpx.MockTransport(fake.handler))
    with TestClient(app) as client:
        ask(client, "card 4111 1111 1111 1111", model="fast")
    assert "4111 1111 1111 1111" in seen[0]
