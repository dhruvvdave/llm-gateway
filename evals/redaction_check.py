"""How much of a prompt's personal data does redaction catch, and what does it wrongly mask? Offline.

Builds synthetic texts (seeded, nothing real): transaction-style lines with one identifier each, of every
kind gateway/redact.py knows, written in the formats people use; and decoys that look numeric but aren't
identifiers (store numbers, amounts, dates, times, reference numbers, postal codes), plus the 300 eval
transactions. Reports, per kind, how many identifiers were masked (recall) and how many decoys were masked
by mistake, and what masking costs per message.

    python evals/redaction_check.py
"""

from __future__ import annotations

import json
import random
import string
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gateway.redact import Redaction, luhn_ok

rng = random.Random(11)
PREFIX = ["E-TRANSFER TO", "PAYMENT FROM", "Please update my file:", "Customer note -", "REFUND TO", "Hi, it's"]


def luhn_complete(body: str) -> str:
    return next(body + d for d in string.digits if luhn_ok(body + d))


def card() -> str:
    first, length = rng.choice([("4", 16), ("51", 16), ("55", 16), ("34", 15), ("37", 15), ("6011", 16)])
    digits = luhn_complete(first + "".join(rng.choices(string.digits, k=length - len(first) - 1)))
    if length == 15:
        groups = [digits[:4], digits[4:10], digits[10:]]
    else:
        groups = [digits[i:i + 4] for i in range(0, 16, 4)]
    return rng.choice([" ", "-", ""]).join(groups)


def email() -> str:
    user = rng.choice(["jane.doe", "m_singh", "alex+bank", "t.nguyen42", "priya"])
    return f"{user}@{rng.choice(['example.com', 'mail.example.ca', 'corp.example.co.uk'])}"


def phone() -> str:
    a, b, c = rng.randint(201, 989), rng.randint(200, 999), rng.randint(0, 9999)
    return rng.choice([f"({a}) {b}-{c:04d}", f"{a}-{b}-{c:04d}", f"{a}.{b}.{c:04d}", f"+1 {a} {b} {c:04d}",
                       f"1-{a}-{b}-{c:04d}"])


def sin() -> str:
    d = luhn_complete(str(rng.choice([1, 2, 3, 4, 5, 6, 7, 9])) + "".join(rng.choices(string.digits, k=7)))
    sep = rng.choice([" ", "-"])
    return f"{d[:3]}{sep}{d[3:6]}{sep}{d[6:]}"


def ssn() -> str:
    return f"{rng.randint(1, 899):03d}-{rng.randint(1, 99):02d}-{rng.randint(1, 9999):04d}".replace("666-", "667-")


def iban() -> str:
    cc, length = rng.choice([("GB", 22), ("DE", 22), ("FR", 27), ("NL", 18)])
    bban = "".join(rng.choices(string.ascii_uppercase, k=4)) + "".join(rng.choices(string.digits, k=length - 8))
    num = int("".join(str(int(ch, 36)) for ch in bban + cc + "00"))
    raw = f"{cc}{98 - num % 97:02d}{bban}"
    return " ".join(raw[i:i + 4] for i in range(0, len(raw), 4)) if rng.random() < 0.5 else raw


KINDS = {"CARD": card, "EMAIL": email, "PHONE": phone, "SIN": sin, "SSN": ssn, "IBAN": iban}


def decoy() -> tuple[str, str]:
    kind = rng.choice(["store", "amount", "date", "time", "ref8", "ref12", "postal", "ref16", "ref333"])
    v = {
        "store": lambda: f"LOBLAWS #{rng.randint(100, 9999)}",
        "amount": lambda: f"-${rng.randint(1, 99999):,}.{rng.randint(0, 99):02d}",
        "date": lambda: f"2026-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}",
        "time": lambda: f"{rng.randint(0, 23):02d}:{rng.randint(0, 59):02d}",
        "ref8": lambda: "".join(rng.choices(string.digits, k=8)),
        "ref12": lambda: "".join(rng.choices(string.digits, k=12)),
        "postal": lambda: f"M{rng.randint(1, 9)}{rng.choice('ABCEGH')} {rng.randint(1, 9)}{rng.choice('JKLMN')}{rng.randint(1, 9)}",
        "ref16": lambda: "".join(rng.choices(string.digits, k=16)),
        "ref333": lambda: " ".join("".join(rng.choices(string.digits, k=3)) for _ in range(3)),
    }[kind]()
    return kind, f"{rng.choice(PREFIX)} {v} {rng.choice(['ok', 'thanks', '-$12.00', 'TORONTO ON'])}"


def main() -> None:
    n = 1000
    print("| Identifier | Examples | Masked |")
    print("|---|---|---|")
    elapsed, msgs = 0.0, 0
    for kind, make in KINDS.items():
        hit = 0
        for _ in range(n):
            text = f"{rng.choice(PREFIX)} {make()} {rng.choice(['ok', 'thanks', '-$12.00'])}"
            r = Redaction()
            t0 = time.perf_counter()
            r.mask(text)
            elapsed += time.perf_counter() - t0
            msgs += 1
            hit += r.counts.get(kind, 0) == 1
        print(f"| {kind} | {n} | {hit / n:.1%} |")
    print()
    print("| Decoy | Examples | Wrongly masked |")
    print("|---|---|---|")
    by: dict[str, list[int]] = {}
    for _ in range(9 * n):
        kind, text = decoy()
        r = Redaction()
        r.mask(text)
        by.setdefault(kind, []).append(r.total > 0)
    tx = [json.loads(line)["text"] for line in (ROOT / "evals/data/transactions.jsonl").read_text().splitlines()]
    by["eval transactions"] = [Redaction().mask(t) != t for t in tx]
    for kind, flags in by.items():
        print(f"| {kind} | {len(flags)} | {sum(flags) / len(flags):.1%} |")
    print()
    print(f"Masking cost: {elapsed / msgs * 1e6:.0f} µs per message (mean over {msgs})")


if __name__ == "__main__":
    main()
