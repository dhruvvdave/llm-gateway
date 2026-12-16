"""Mask personal and financial identifiers before a prompt leaves for a provider, and put them back after.

Some free tiers may train on prompts. With redaction on (GATEWAY_REDACT=true), the gateway replaces what it
finds in the request's messages with placeholders such as [CARD_1] or [EMAIL_2], sends that, and swaps the
originals back into the answer, so the client sees its own data and the provider never does. The same value
gets the same placeholder throughout a request, so the model can still tell two cards apart.

What it finds, and how it avoids false alarms on ordinary transaction text (store numbers, amounts, dates):
    CARD    13-19 digits, optionally grouped by spaces or dashes, that pass the Luhn check
    IBAN    two letters, two check digits and 11-30 letters/digits that pass the mod-97 check
    SIN     Canadian social insurance number: 9 digits in 3-3-3 groups that pass Luhn
    SSN     US social security number: 3-2-4 digits with dashes, outside the ranges never issued
    EMAIL   name@domain.tld
    PHONE   North American numbers: optional +1, area code, 7 digits, in the usual separators

It is a pattern matcher, not a guarantee: a name or an address in free text passes through. Keep using
synthetic data with free tiers; this is the seatbelt, not the brakes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

PLACEHOLDER = re.compile(r"\[(CARD|IBAN|SIN|SSN|EMAIL|PHONE)_(\d+)\]")


def luhn_ok(digits: str) -> bool:
    total, double = 0, False
    for ch in reversed(digits):
        d = ord(ch) - 48
        if double:
            d = d * 2 - 9 if d > 4 else d * 2
        total += d
        double = not double
    return total % 10 == 0


def iban_ok(raw: str) -> bool:
    s = raw.replace(" ", "").upper()
    if not 15 <= len(s) <= 34:
        return False
    moved = s[4:] + s[:4]
    try:
        n = int("".join(str(int(c, 36)) for c in moved))
    except ValueError:
        return False
    return n % 97 == 1


def ssn_ok(raw: str) -> bool:
    area, group, serial = raw.split("-")
    return area not in ("000", "666") and not area.startswith("9") and group != "00" and serial != "0000"


# Order matters: earlier kinds claim their text first (a card number is not also a phone number).
_PATTERNS: list[tuple[str, re.Pattern, callable]] = [
    ("EMAIL", re.compile(r"(?<![\w.+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![\w-])"), None),
    ("IBAN", re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b"), iban_ok),
    ("CARD", re.compile(r"(?<![\d-])\d(?:[ -]?\d){12,18}(?![\d-])"),
     lambda m: luhn_ok(re.sub(r"\D", "", m))),
    ("SSN", re.compile(r"(?<![\d-])\d{3}-\d{2}-\d{4}(?![\d-])"), ssn_ok),
    ("SIN", re.compile(r"(?<![\d-])\d{3}([ -])\d{3}\1\d{3}(?![\d-])"),
     lambda m: m[0] not in "08" and luhn_ok(re.sub(r"\D", "", m))),
    ("PHONE", re.compile(r"(?<![\w+])(?:\+?1[ .-]?)?(?:\(\d{3}\)\s?|\d{3}[ .-])\d{3}[ .-]\d{4}(?!\d)"), None),
]


@dataclass
class Redaction:
    """What one request had masked: placeholder -> original, plus counts per kind."""

    originals: dict[str, str] = field(default_factory=dict)
    _by_value: dict[tuple[str, str], str] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)

    def mask(self, text: str) -> str:
        for kind, pattern, check in _PATTERNS:
            def swap(m: re.Match, kind=kind, check=check) -> str:
                value = m.group(0)
                if PLACEHOLDER.fullmatch(value) or (check is not None and not check(value)):
                    return value
                key = (kind, re.sub(r"[\s().-]", "", value).lower())
                if key not in self._by_value:
                    n = self.counts.get(kind, 0) + 1
                    self.counts[kind] = n
                    self._by_value[key] = f"[{kind}_{n}]"
                    self.originals[f"[{kind}_{n}]"] = value
                return self._by_value[key]

            text = pattern.sub(swap, text)
        return text

    def restore(self, text: str) -> str:
        if not self.originals or not text:
            return text
        return PLACEHOLDER.sub(lambda m: self.originals.get(m.group(0), m.group(0)), text)

    @property
    def total(self) -> int:
        return len(self.originals)


def redact_messages(messages: list[dict]) -> tuple[list[dict], Redaction]:
    """A copy of the messages with identifiers masked in every text part, and the mapping to undo it."""
    r = Redaction()
    out = []
    for msg in messages:
        msg = dict(msg)
        content = msg.get("content")
        if isinstance(content, str):
            msg["content"] = r.mask(content)
        elif isinstance(content, list):
            parts = []
            for part in content:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    part = {**part, "text": r.mask(part["text"])}
                parts.append(part)
            msg["content"] = parts
        out.append(msg)
    return out, r


def restore_body(body: dict, r: Redaction) -> dict:
    """Put the originals back into a chat completion's message contents."""
    if not r.originals:
        return body
    body = dict(body)
    choices = []
    for choice in body.get("choices") or []:
        choice = dict(choice)
        for key in ("message", "delta"):
            if isinstance(choice.get(key), dict) and isinstance(choice[key].get("content"), str):
                choice[key] = {**choice[key], "content": r.restore(choice[key]["content"])}
        choices.append(choice)
    body["choices"] = choices
    return body


class StreamRestorer:
    """Restores placeholders in streamed text, where one can arrive split across chunks: text from an
    unclosed '[' is held back until it closes or clearly isn't a placeholder."""

    MAX_HOLD = 16  # longer than any placeholder

    def __init__(self, r: Redaction):
        self.r = r
        self.held = ""

    def feed(self, piece: str) -> str:
        text = self.held + piece
        self.held = ""
        cut = text.rfind("[")
        if cut != -1 and "]" not in text[cut:] and len(text) - cut < self.MAX_HOLD:
            text, self.held = text[:cut], text[cut:]
        return self.r.restore(text)

    def flush(self) -> str:
        text, self.held = self.held, ""
        return self.r.restore(text)
