"""A fake OpenAI-compatible provider for load tests and failure injection.

Load-testing free tiers would burn quotas and break their terms, so Locust hits this instead.
Behaviour is set by environment variables and can be changed at runtime with POST /admin/config:

    MOCK_LATENCY_MS     median latency (default 300)
    MOCK_LATENCY_SIGMA  log-normal spread (default 0.5): a long right tail, like real providers
    MOCK_ERROR_RATE     fraction of requests that return 500 (default 0.0)
    MOCK_RATE_LIMIT_RPS requests/second before returning 429 (default 0 = unlimited)
    MOCK_STALL_RATE     fraction of requests that stall, like a free tier queueing a request (default 0)
    MOCK_STALL_MS       how long a stalled request waits on top of its latency (default 3000)
    MOCK_REASONER_429_RATE  fraction of mock-reasoner requests that get a 429 (Retry-After 1), like a free
                        tier out of quota, so its fallback chain gets used (default 0)

With "stream": true it streams the answer as SSE chunks: the first token arrives after about a quarter of
the latency (prefill), the rest is spread over the remainder (decode), so time to first token is measurable.

Responses to the eval's classification prompt are JSON with a category and a confidence. mock-small
is wrong and unsure more often than mock-large, so the cascade policy has something to do.

mock-reasoner acts like a reasoning model (gpt-oss on Groq): it "thinks" for a random number of hidden
tokens (median 20) that come out of max_tokens before the answer. If the cap runs out first it returns an
empty answer with finish_reason "length". Like the real model, a finished answer always sounds confident,
right or wrong. Usage reports the thinking in completion_tokens_details.reasoning_tokens.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
import time
from collections import deque

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI(title="mock-provider")

CONFIG = {
    "latency_ms": float(os.environ.get("MOCK_LATENCY_MS", "300")),
    "latency_sigma": float(os.environ.get("MOCK_LATENCY_SIGMA", "0.5")),
    "error_rate": float(os.environ.get("MOCK_ERROR_RATE", "0")),
    "rate_limit_rps": float(os.environ.get("MOCK_RATE_LIMIT_RPS", "0")),
    "stall_rate": float(os.environ.get("MOCK_STALL_RATE", "0")),
    "stall_ms": float(os.environ.get("MOCK_STALL_MS", "3000")),
    "reasoner_429_rate": float(os.environ.get("MOCK_REASONER_429_RATE", "0")),
}
QUALITY = {"mock-small": 0.70, "mock-large": 0.93, "mock-reasoner": 0.90}  # chance of the right answer
REASONING = {"mock-reasoner": (20, 0.5)}  # median hidden reasoning tokens, log-normal spread
_recent: deque = deque()

_EXPECTED = re.compile(r"\[\[expected:([a-z_]+)\]\]")  # eval prompts may carry a hidden label for the mock
_CATEGORIES = ["groceries", "dining", "transport", "utilities", "rent", "entertainment", "shopping",
               "health", "income", "transfer", "subscriptions", "travel"]


def _tokens(text: str) -> int:
    return max(1, len(text) // 4)


@app.post("/admin/config")
async def set_config(update: dict):
    CONFIG.update({k: float(v) for k, v in update.items() if k in CONFIG})
    return CONFIG


@app.get("/health")
async def health():
    return {"status": "ok", **CONFIG}


@app.post("/v1/chat/completions")
async def chat(request: Request):
    body = await request.json()
    model = body.get("model", "mock-small")
    prompt = "\n".join(str(m.get("content", "")) for m in body.get("messages", []))

    now = time.monotonic()
    if CONFIG["rate_limit_rps"] > 0:
        while _recent and now - _recent[0] > 1:
            _recent.popleft()
        if len(_recent) >= CONFIG["rate_limit_rps"]:
            return JSONResponse({"error": {"message": "rate limited"}}, status_code=429, headers={"retry-after": "1"})
        _recent.append(now)

    if model == "mock-reasoner" and random.random() < CONFIG["reasoner_429_rate"]:
        return JSONResponse({"error": {"message": "rate limited (tokens per day)"}}, status_code=429,
                            headers={"retry-after": "1"})

    delay = random.lognormvariate(0, CONFIG["latency_sigma"]) * CONFIG["latency_ms"] / 1000
    if model == "mock-large":
        delay *= 2.5  # the big model is slower
    if CONFIG["stall_rate"] and random.random() < CONFIG["stall_rate"]:
        delay += CONFIG["stall_ms"] / 1000
    stream = bool(body.get("stream"))
    await asyncio.sleep(delay * 0.25 if stream else delay)

    if random.random() < CONFIG["error_rate"]:
        return JSONResponse({"error": {"message": "injected failure"}}, status_code=500)

    match = _EXPECTED.search(prompt)
    if match:
        quality = QUALITY.get(model, 0.8)
        correct = random.random() < quality
        category = match.group(1) if correct else random.choice([c for c in _CATEGORIES if c != match.group(1)])
        confidence = round(random.uniform(0.75, 0.98) if correct else random.uniform(0.3, 0.8), 2)
        content = json.dumps({"category": category, "confidence": confidence})
    else:
        content = (f"This is a mock reply from {model}. It streams a few words at a time, "
                   "so time to first token is shorter than the full latency.")

    max_tokens = body.get("max_tokens") or body.get("max_completion_tokens") or 64
    finish_reason = "stop"
    usage_extra = {}
    if model in REASONING:
        median, sigma = REASONING[model]
        reasoning = max(1, round(random.lognormvariate(0, sigma) * median))
        if match:
            confidence = round(random.uniform(0.9, 0.99), 2)  # sounds sure either way, like the real one
            content = json.dumps({"category": category, "confidence": confidence})
        if reasoning + _tokens(content) > max_tokens:
            reasoning, content, finish_reason = min(reasoning, max_tokens), "", "length"
        completion_tokens = min(max_tokens, reasoning + _tokens(content))
        usage_extra = {"completion_tokens_details": {"reasoning_tokens": reasoning}}
    else:
        completion_tokens = min(max_tokens, _tokens(content))
    prompt_tokens = _tokens(prompt)
    usage = {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
             "total_tokens": prompt_tokens + completion_tokens}
    if stream:
        return StreamingResponse(_stream(model, content, delay * 0.75, usage), media_type="text/event-stream")
    return {
        "id": f"mock-{random.getrandbits(48):x}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": finish_reason}],
        "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
                  "total_tokens": prompt_tokens + completion_tokens, **usage_extra},
    }


async def _stream(model: str, content: str, decode_s: float, usage: dict):
    cid = f"mock-{random.getrandbits(48):x}"
    base = {"id": cid, "object": "chat.completion.chunk", "created": int(time.time()), "model": model}
    words = re.findall(r"\S+\s*", content) or [content]
    for i, word in enumerate(words):
        if i:
            await asyncio.sleep(decode_s / len(words))
        delta = {"role": "assistant", "content": word} if i == 0 else {"content": word}
        yield f"data: {json.dumps({**base, 'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]})}\n\n"
    yield f"data: {json.dumps({**base, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]})}\n\n"
    yield f"data: {json.dumps({**base, 'choices': [], 'usage': usage})}\n\n"
    yield "data: [DONE]\n\n"
