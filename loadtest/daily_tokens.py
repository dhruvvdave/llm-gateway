"""Does tracking Groq's tokens-per-day limit stop the gateway hitting it? A simulated day, in-process.

Groq's free tier allows 200K tokens a day per model. A fake Groq enforces that (a 24 h sliding window,
like the gateway's) and answers 429 once it is used up. Requests for `fast` arrive at a steady rate for
24 simulated hours; `fast` falls back to `local-small` (a fake Ollama). The run is repeated with the
gateway's `tpd` limit off (as before) and on.

    python loadtest/daily_tokens.py                    # one request every 30 s, ~420 tokens each
    python loadtest/daily_tokens.py --reserve 0.25     # 4 in 5 requests are a low-priority batch job: does
                                                       # interactive traffic still reach Groq late in the day?

What it counts: calls Groq answered with 429 (wasted round trips, each one adds latency to a request and
a strike against the key), requests that still reached Groq's paid-for-nothing quota, and requests served.
No network, no keys, no real time: the clock is simulated.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import deque
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from gateway.config import load_settings
from gateway.providers import ProviderClient
from gateway.router import NoRouteError, Router
from gateway.state import LocalState

DAY = 86_400.0


class Clock:
    def __init__(self) -> None:
        self.t = 1_000_000.0

    def __call__(self) -> float:
        return self.t


def completion(prompt_tokens: int, completion_tokens: int) -> dict:
    return {
        "id": "x", "object": "chat.completion", "created": 0, "model": "m",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": "groceries"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                  "total_tokens": prompt_tokens + completion_tokens},
    }


class FakeGroq:
    def __init__(self, clock: Clock, tpd: int, retry_after: float, prompt_tokens: int, completion_tokens: int):
        self.clock, self.tpd, self.retry_after = clock, tpd, retry_after
        self.pt, self.ct = prompt_tokens, completion_tokens
        self.used: deque = deque()  # (ts, tokens)
        self.served = self.rejected = self.local = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != "api.groq.com":
            self.local += 1
            return httpx.Response(200, json=completion(self.pt, self.ct))
        now = self.clock()
        while self.used and now - self.used[0][0] >= DAY:
            self.used.popleft()
        if sum(t for _, t in self.used) + self.pt + self.ct > self.tpd:
            self.rejected += 1
            return httpx.Response(429, json={"error": {"message": "Rate limit reached: tokens per day (TPD)"}},
                                  headers={"retry-after": str(int(self.retry_after))})
        self.used.append((now, self.pt + self.ct))
        self.served += 1
        return httpx.Response(200, json=completion(self.pt, self.ct))


async def simulate(track_tpd: bool, args, reserve: float | None = None) -> dict:
    os.environ.setdefault("GROQ_API_KEY", "sim")
    os.environ.setdefault("OLLAMA_BASE_URL", "http://ollama.local/v1")
    settings = load_settings(ROOT / "config/providers.yaml")
    settings.cache["enabled"] = False  # every request is distinct in real traffic
    limits = settings.providers["groq"].limits
    limits["rpd"] = None  # isolate the token limit (the request limit is tracked either way)
    if not track_tpd:
        limits.pop("tpd", None)
    if reserve is not None:
        settings.providers["groq"].reserve = reserve
    clock = Clock()
    groq = FakeGroq(clock, args.groq_tpd, args.retry_after, args.prompt_tokens, args.completion_tokens)
    client = httpx.AsyncClient(transport=httpx.MockTransport(groq.handler))

    async def no_sleep(_s: float) -> None:
        return None

    router = Router(settings, ProviderClient(client), state=LocalState(clock), sleep=no_sleep)
    content = "x" * (args.prompt_tokens * 4)  # the gateway estimates 4 characters per token
    served = failed = 0
    interactive = interactive_groq = 0
    n = int(DAY / args.every)
    for i in range(n):
        low = reserve is not None and i % 5 != 0  # with a reserve: 4 in 5 requests come from a batch job
        try:
            res = await router.route({"model": "fast", "messages": [{"role": "user", "content": content}],
                                      "max_tokens": args.completion_tokens}, use_cache=False,
                                     priority="low" if low else None)
            served += 1
            if reserve is not None and not low:
                interactive += 1
                interactive_groq += res.provider == "groq"
        except NoRouteError:
            failed += 1
        clock.t += args.every
    await client.aclose()
    return {"requests": n, "served": served, "failed": failed, "groq_served": groq.served,
            "groq_429": groq.rejected, "fallback_served": groq.local, "interactive": interactive,
            "interactive_groq": interactive_groq}


async def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--every", type=float, default=30, help="seconds between requests (default 30)")
    p.add_argument("--prompt-tokens", type=int, default=380)
    p.add_argument("--completion-tokens", type=int, default=40)
    p.add_argument("--groq-tpd", type=int, default=200_000, help="what the fake Groq allows per day")
    p.add_argument("--retry-after", type=float, default=60, help="Retry-After on Groq's 429 (seconds)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--reserve", type=float, default=None,
                   help="compare no reserve with this share of Groq's limits kept from low-priority requests")
    args = p.parse_args()
    if args.reserve is not None:
        rows = {"no reserve (before)": await simulate(True, args, 0.0),
                f"reserve {args.reserve:.0%}": await simulate(True, args, args.reserve)}
        print("| Gateway | Interactive requests | Of those served by Groq | Groq 429s |")
        print("|---|---|---|---|")
        for name, r in rows.items():
            print(f"| {name} | {r['interactive']} | {r['interactive_groq']} "
                  f"({r['interactive_groq'] / r['interactive']:.0%}) | {r['groq_429']} |")
        return
    rows = {"tpd off (before)": await simulate(False, args), "tpd on (after)": await simulate(True, args)}
    if args.json:
        print(json.dumps(rows, indent=2))
        return
    print("| Gateway | Requests | Served | Served by Groq | Groq 429s | Served by fallback |")
    print("|---|---|---|---|---|---|")
    for name, r in rows.items():
        print(f"| {name} | {r['requests']} | {r['served']} | {r['groq_served']} | {r['groq_429']} | "
              f"{r['fallback_served']} |")


if __name__ == "__main__":
    asyncio.run(main())
