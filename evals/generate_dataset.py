"""Generate a synthetic, labelled bank-transaction dataset for the classification eval.

Everything is made up: merchants, amounts, descriptors. Never put real financial data through
free tiers, since some of them may train on prompts.

    python evals/generate_dataset.py --n 300 --out evals/data/transactions.jsonl
"""

from __future__ import annotations

import argparse
import json
import random

CATEGORIES: dict[str, list[str]] = {
    "groceries": ["LOBLAWS #{n}", "NO FRILLS {n}", "METRO {n} TORONTO", "FRESHCO #{n}", "FARM BOY {n}", "WHOLE FOODS MKT {n}"],
    "dining": ["TIM HORTONS #{n}", "STARBUCKS {n}", "UBER *EATS", "DOORDASH*{w}", "PIZZA PIZZA {n}", "SQ *{w} CAFE"],
    "transport": ["UBER *TRIP", "PRESTO AUTOLOAD", "SHELL {n}", "PETRO-CANADA {n}", "LYFT *RIDE", "GREEN P PARKING {n}"],
    "utilities": ["TORONTO HYDRO", "ENBRIDGE GAS", "ROGERS *{n}", "BELL CANADA", "CITY OF TORONTO WATER"],
    "rent": ["E-TRANSFER RENT {w} PROPERTY MGMT", "PREAUTH RENT {n} {w} APTS", "RENT PAYMENT UNIT {n}"],
    "entertainment": ["CINEPLEX {n}", "TICKETMASTER*{w}", "STEAM PURCHASE", "PLAYSTATION NETWORK", "BOWLERO {n}"],
    "shopping": ["AMAZON.CA*{w}", "BEST BUY #{n}", "WINNERS {n}", "UNIQLO {n}", "CANADIAN TIRE #{n}", "IKEA {n}"],
    "health": ["SHOPPERS DRUG MART #{n}", "REXALL {n}", "DR {w} DENTAL", "GOODLIFE FITNESS", "PHYSIO {w} CLINIC"],
    "income": ["PAYROLL DEPOSIT {w} INC", "DIRECT DEP {w} CORP", "CRA GST/HST CREDIT", "E-TRANSFER FROM {w}"],
    "transfer": ["TFR TO SAVINGS {n}", "ONLINE BANKING TRANSFER {n}", "TFR TO TFSA", "INTERAC E-TRF {n} TO {w}"],
    "subscriptions": ["NETFLIX.COM", "SPOTIFY P{n}", "APPLE.COM/BILL", "GOOGLE *YOUTUBE PREMIUM", "OPENAI *CHATGPT", "DISNEY PLUS"],
    "travel": ["AIR CANADA {n}", "VIA RAIL {n}", "AIRBNB *{w}", "MARRIOTT {w}", "EXPEDIA {n}", "PORTER AIRLINES"],
}
AMOUNTS = {
    "groceries": (15, 220), "dining": (4, 90), "transport": (3, 95), "utilities": (40, 260), "rent": (1200, 2900),
    "entertainment": (10, 150), "shopping": (12, 600), "health": (8, 300), "income": (300, 4200),
    "transfer": (50, 3000), "subscriptions": (5, 30), "travel": (80, 1400),
}
WORDS = ["MAPLE", "NORTHSTAR", "HARBOUR", "KING", "LAKESHORE", "PINE", "SUMMIT", "RIVERSIDE", "BLOOR", "QUEEN"]


def make_row(rng: random.Random, i: int) -> dict:
    category = rng.choice(list(CATEGORIES))
    template = rng.choice(CATEGORIES[category])
    descriptor = template.format(n=rng.randint(100, 9999), w=rng.choice(WORDS))
    lo, hi = AMOUNTS[category]
    amount = round(rng.uniform(lo, hi), 2)
    sign = "+" if category == "income" else "-"
    return {"id": f"tx-{i:04d}", "text": f"{descriptor} {sign}${amount:,.2f}", "label": category}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=300)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", default="evals/data/transactions.jsonl")
    args = ap.parse_args()

    rng = random.Random(args.seed)
    with open(args.out, "w") as f:
        f.writelines(json.dumps(make_row(rng, i)) + "\n" for i in range(args.n))
    print(f"wrote {args.n} rows to {args.out}")


if __name__ == "__main__":
    main()
