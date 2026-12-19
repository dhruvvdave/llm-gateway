# llm-gateway

An OpenAI-compatible gateway that sits between an app and its LLMs. Every request goes through it.
It picks the cheapest model that meets a quality bar, retries or falls back when a provider fails,
stays under free-tier rate limits, and records cost, latency and quality for every call.

It runs entirely for free: a local model through Ollama, plus the free tiers of Groq, Gemini and OpenRouter.
Because nothing is paid for, the gateway computes **shadow cost**, what each request would have cost at
the provider's public paid price, so cost comparisons stay meaningful.

```
            ┌────────────────────────── llm-gateway (FastAPI) ──────────────────────────┐
 client ──► │ policy (fixed / rules / cascade) → fallback chain → quota check → breaker │ ──► Ollama (local)
 (OpenAI    │  → reasoning budget → retries w/ backoff → cache → stream relay (SSE)     │ ──► Groq free tier
  SDK)      │  → shadow cost → SQLite log                                               │ ──► Gemini free tier
            └──────┬──────────────────────────┬─────────────────────────┬───────────────┘ ──► OpenRouter :free
                   │ limits, quotas,          │ /metrics                │ OTLP traces        ──► mock (load tests)
                   │ breakers, cache          │                         │ (optional)
                 Redis                  Prometheus ──► Grafana ◄──── Tempo
```

## Results at a glance

Every feature ships with a measured before and after. Details and how to rerun each are in the sections below.

| Feature | Measured | Before | After | Where |
|---|---|---|---|---|
| Cascade distrusts cut-off answers | accuracy, real providers, n=50 | 86% | 94% | [Evals](#real-providers-first-50-examples) |
| Streaming | time to first token p50, mock | 292 ms | 82 ms | [Streaming](#streaming) |
| Shared state in Redis | 60/min key limit with 2 processes | 120/min let through | 60/min | [Shared state](#shared-state-across-processes) |
| Shared state in Redis | throughput, 1 → 2 processes | 260 req/s | 432 req/s | [Shared state](#shared-state-across-processes) |
| Tracing | p50 / p99 at a 20 ms mock, off → on | 29 / 100 ms | 33 / 120 ms | [Tracing](#tracing) |
| Tracing found a wasted backoff | failover from a dead provider | 1.75 s | 0.75 s | [Tracing](#tracing) |
| Daily token limit tracked | 429s from Groq in a simulated day past its 200K tokens | 1,202 | 0 | [Models and limits](#models-and-limits) |
| Hedged requests (mock, 2% of calls stall 3 s) | p99 latency, hedge after 650 ms | 3,220 ms | 1,025 ms (+7.7% calls) | [Hedged requests](#hedged-requests) |
| Per-key daily budget | shadow $ one key spent in 1,000 requests, $0.01 budget | $0.0803 | $0.0116 | [Daily budgets](#daily-budgets-per-key) |
| Budget downgrade at 80% | requests served within that $0.01 | 144 | 308 | [Daily budgets](#daily-budgets-per-key) |
| Request deadline (90 s default) | worst case when every provider hangs | 180 s | 90 s | [Deadlines](#request-deadlines) |
| Automatic hedge delay | extra calls after the provider slows 2x, fixed 650 ms vs auto | 44.0% | 6.3% | [Hedged requests](#automatic-hedge-delay) |
| Redaction (`GATEWAY_REDACT`) | card numbers, emails, phones, SIN/SSN, IBANs reaching the provider | 100% | 0% of 6,000 synthetic (8 µs/msg) | [Redaction](#redacting-identifiers) |
| Cached-prompt pricing | shadow cost error, 1,500-token system prompt, `strong` | +294% | 0% | [Prompt caching](#prompt-caching-and-shadow-cost) |
| Cost cap per request (`x-max-cost-usd`) | requests over a $0.0005 cap, 1,000 mixed-length prompts | 726 | 0 | [Cost caps](#cost-cap-per-request) |
| Quota reserve 25% (`x-priority: low` for batch) | interactive requests served by Groq in a simulated day | 96 | 191 | [Models and limits](#models-and-limits) |
| Request coalescing | upstream calls for a 10 s burst of 1,000 requests, 80% repeats, cache on | 367 | 245 | [Coalescing](#coalescing-identical-requests) |
| Local model concurrency limit | 504s when `local-small` gets 1.5x what the laptop can generate | 95 of 245 | 0 (108 overflowed to Groq) | [Local model](#a-local-model-that-is-already-busy) |
| Request log group commit | rows/s written, 50 concurrent writers | 2,803 | 69,706 | [Request log](#request-log-writes) |
| Context windows | long prompts sent to the 4k local model and cut off silently, of 1,000 | 114 | 0 | [Context windows](#context-windows) |
| Request log retention (14 days) | log file after 90 days at 10k requests/day | 96.5 MB | 16.1 MB | [Request log](#request-log-writes) |
| Retry budget 20% | calls to a provider failing 50% of the time, per request | 1.67 | 1.19 (p95 2.42 → 1.61 s) | [Retry budget](#retry-budget) |
| Stale-if-error cache (1 day) | 503s during two 30-min outages of every provider | 214 of 360 | 115 | [Stale answers](#stale-answers-during-an-outage) |
| Request body limit (4 MiB) | one 50 MB request: gateway time / peak extra memory | 2.4 s / 201 MB | 0.13 s / 1 MB | [Access keys](#access-keys-and-public-deploy) |
| Drain on restart (60 s grace) | 15 s requests cut off by a restart, of 20 | 20 | 0 | [Access keys](#access-keys-and-public-deploy) |
| Reasoning budget 200 (mock only) | cascade shadow cost / 1k req | $0.0342 | $0.0244 | [Reasoning budget](#reasoning-budget-room-for-the-fast-tier-to-think) |

The reasoning budget is off by default until the real-provider run decides it; the mock can't say whether it
helps accuracy.

## What it does

| Area | Details |
|---|---|
| API | `POST /v1/chat/completions` (with or without `stream=true`) and `GET /v1/models`, OpenAI-compatible. Use `model="auto"` or a logical model name. |
| Routing policies | **fixed** (always one model), **rules** (by prompt length and task), **cascade** (cheap model first, escalate when its answer reports low confidence). |
| Reliability | Timeouts, retries with exponential backoff on 5xx/network errors only, fallback chains per model, a per-provider circuit breaker with half-open probes, optional hedged requests against slow calls. |
| Quota-aware routing | Tracks each provider's requests per minute and per day and tokens per minute and per day in sliding windows and routes around a provider *before* it would 429. A real 429 puts the provider on cooldown for its `Retry-After`. |
| Reasoning budget | Reasoning models (gpt-oss) think out of `max_tokens`. `reasoning_budget` on a model adds room on top of the client's cap for that model only; `x-reasoning-budget: N` overrides it per request. Off by default. |
| Cost | Shadow cost per request from `config/providers.yaml` prices, with prompt tokens the provider served from its prompt cache at the cached price. A cascade is charged for every step it ran. |
| Cache | LRU + TTL cache for deterministic requests (temperature 0 or unset). `x-cache: bypass` skips it. |
| Shared state | With `REDIS_URL` set, per-key rate limits, provider quotas, circuit breakers and the cache live in Redis, so several gateway processes or replicas enforce one limit instead of one each. Without it, they stay in memory. If Redis goes away, the gateway keeps serving on in-memory state and reconnects by itself. |
| Observability | Prometheus metrics and a provisioned Grafana dashboard: throughput, error rate, p50/p95/p99, time to first token, shadow cost, cache hit ratio, fallbacks, escalations, breaker state, quota skips. With tracing on, latency and time-to-first-token points link to their traces. |
| Tracing | Optional OpenTelemetry traces: one per request, with spans for the routing decision, each model tried and each upstream attempt, retry and cascade step. Stored in Tempo, opened from Grafana. Off unless an OTLP endpoint is set. |
| Web UI | A dark chat page at http://localhost:8000. The ⋯ menu picks Auto, Auto with a policy, or one model. Each reply shows the served model, latency and shadow cost, with provider, tokens and routing trace one click away. Plain HTML/CSS/JS served by the gateway, no build step. |
| Request log | One SQLite row per request (policy, model, provider, attempts, tokens, cost, latency, run tag). |
| Evals | 300 synthetic bank transactions in 12 categories; a script that scores each policy on accuracy, cost and latency, caching results so daily caps are never paid twice. |
| Load testing | Locust against a mock provider with configurable latency, error rate and rate limiting, so free tiers are never hammered. |

## Quick start

```bash
cp .env.example .env          # add whichever free keys you have; providers without a key are skipped
docker compose up -d          # gateway :8000, Redis, Ollama :11434, Prometheus :9090, Grafana :3000
                              # add --profile tracing for Tempo (see Tracing)
docker compose run --rm ollama-pull   # one-time download of the local model (qwen2.5:1.5b)
```

```bash
curl localhost:8000/v1/chat/completions -H 'content-type: application/json' -d '{
  "model": "auto",
  "messages": [{"role": "user", "content": "Categorize: LOBLAWS #1123 -$86.12"}]
}'
```

Every response carries an `x_gateway` block saying what happened:

```json
"x_gateway": {"policy": "rules", "served_model": "local-small", "provider": "ollama",
              "attempts": 1, "cache_hit": false, "latency_ms": 412.3, "shadow_cost_usd": 0.0,
              "trace": ["served:local-small"]}
```

Or use the OpenAI SDK:

```python
from openai import OpenAI
client = OpenAI(base_url="http://localhost:8000/v1", api_key="unused")
client.chat.completions.create(model="auto", messages=[...], extra_headers={"x-routing-policy": "cascade"})
```

Request headers: `x-routing-policy` (fixed | rules | cascade), `x-task` (hint for the rules policy, e.g. `classify`),
`x-run-tag` (label in the request log), `x-cache: bypass`, `x-reasoning-budget: N` (0-4096, extra thinking room
for reasoning models), `x-request-timeout: S` (seconds the whole request may take; 504 when it runs out),
`x-max-cost-usd: D` (the most this request may cost at paid prices; see [Cost caps](#cost-cap-per-request)),
`x-priority: low` (batch work such as evals; leaves each provider's reserved quota to interactive traffic). With tracing on, every response carries `x-trace-id`.

Open http://localhost:8000 to chat through the gateway. Requests from the page carry the run tag `ui`, so you
can leave them out of eval results.

Grafana is at http://localhost:3000 (dashboard **LLM Gateway**). Provider health, breaker state and quota use
are at `GET /admin/status`; per-key usage at `GET /admin/usage`.

The dashboard's **Saved vs the baseline model** stat compares what requests cost with what the same tokens
would have cost sent straight to `routing.baseline_model` (`strong`), cache hits included. It is an estimate:
another model would have written a different number of tokens. On the mock eval (150 examples per policy) it
reads 0% for fixed, 91% for rules and 65% for cascade, the same as the eval's own cost columns.

### Without Docker

```bash
python -m venv .venv && . .venv/bin/activate && pip install -e '.[dev]'
GATEWAY_CONFIG=config/providers.yaml OLLAMA_BASE_URL=http://localhost:11434/v1 \
  uvicorn --factory gateway.main:create_app --port 8000
```

That keeps rate limits, quotas and breakers in memory, which is right for one process. To run several
(`GATEWAY_WORKERS=2 python -m gateway.serve`), point them at a Redis first, e.g. the one `docker compose up -d redis`
starts: `REDIS_URL=redis://localhost:6379/0`.

## Access keys and public deploy

On your laptop the gateway is open. Anywhere else, set `GATEWAY_API_KEYS` (comma-separated, 16+ characters
each) and clients must send `Authorization: Bearer <key>` (the OpenAI SDK's `api_key` does this). The web UI
asks for the key once and remembers it. `GATEWAY_RATE_LIMIT_RPM` caps chat requests per key so a leaked key
can't drain the free tiers behind the gateway. `/health`, `/metrics` and the UI's static files stay open.

[`docker-compose.prod.yml`](docker-compose.prod.yml) is the public setup: Caddy with automatic HTTPS in front,
the gateway refusing to start without keys, `/metrics` blocked from outside, Grafana and Prometheus on
localhost only (with a password). [`deploy/ORACLE.md`](deploy/ORACLE.md) walks through putting it on Oracle
Cloud's free tier step by step, including a 1 GB fallback without the local model or Grafana.

On SIGTERM (`docker compose up -d` after a change, a reboot) the gateway stops accepting requests and lets the
ones in flight finish for up to `GATEWAY_DRAIN_S` (50 s); the prod compose file gives it a 60 s stop grace
period. Docker's default of 10 s killed anything slower. 20 requests of 15 s each in flight at SIGTERM
(`python loadtest/drain.py`): cut off 20 with 10 s, 0 with 60 s.

Request bodies over `GATEWAY_MAX_BODY_BYTES` (4 MiB; 0 = no limit) get 413 before they are read; a chunked
body is cut off at the limit as it arrives. Caddy enforces the same limit in front. Before, one 50 MB request
(`python loadtest/body_limit.py`) took 2.4 s of the gateway's single event loop and 201 MB of extra memory
on its way to failing; now it costs 0.13 s and 1 MB.

### Daily budgets per key

`GATEWAY_KEY_DAILY_BUDGET_USD` gives every key a daily allowance in shadow dollars (what its requests would
have cost at paid prices). A key that has used it up gets 429 `budget_exceeded`, with `Retry-After` pointing
at 00:00 UTC, when budgets reset. Responses carry `x-gateway-budget-remaining-usd`. Without keys, all clients
share one budget. Cache hits are free. With `REDIS_URL` set, every process shares the count.

The rate limit caps how often a key can ask; the budget caps how much it can spend, which matters because one
request to `strong` costs as much as ten to `fast`. A demo key with a $0.05 budget can be used all day without
draining the free tiers behind it.

`GATEWAY_KEY_BUDGET_DOWNGRADE_AT=0.8` makes the budget soft first: once a key has spent 80%, its `model="auto"`
requests go to `routing.budget_model` (the free local model in the real config) instead of the usual policy,
so the rest of the budget lasts much longer. A request that names a model is left alone.

A request is let in while the key is under budget and charged when it finishes, so the requests already
running when the budget runs out still finish. One key, 1,000 `auto` requests on the fixed policy (the mock's
large model), 20 at a time (`python loadtest/budget.py`):

| Budget | Requests served | On the budget model | Refused | Shadow $ spent by the key |
|---|---|---|---|---|
| none (before) | 1,000 | 0 | 0 | $0.0803 |
| $0.01 | 144 | 0 | 856 | $0.0116 (+15.6%) |
| $0.01, downgrade at 80% | 308 | 189 | 692 | $0.0100 (+0.5%) |

The overshoot is the requests already running when the budget ran out, so it is at most one request's cost
times the key's concurrency; with the downgrade, those last requests are cheap ones and it nearly vanishes.
The downgrade doubled the requests the same $0.01 served.

`GET /admin/usage?hours=24` shows each key's requests, errors, cache hits, tokens and shadow cost over that
window and, with budgets on, what it has spent today and has left. Keys appear by their hash label (`key-1a2b3c4d`,
the same one the logs use), never in full. It reads the request log, which now records the key; with 200,000
rows over 30 days, a 24-hour summary takes about 9 ms.

## Models and limits

Everything lives in [`config/providers.yaml`](config/providers.yaml): providers, free-tier limits, logical
models (`local-small`, `fast`, `strong`, `big-open`, `backup`), their paid prices for shadow cost, fallback
chains and policy settings. **Free-tier limits and model IDs drift**; check each provider's console and
edit the YAML, not the code.

A provider's `limits` take `rpm`, `rpd` (requests per minute and day), `tpm` and `tpd` (tokens per minute and
day). Groq's free tier allows 200K tokens a day; once those are gone it answers every request with a 429, and
before `tpd` was tracked the gateway found out by asking. A simulated day against a fake Groq that enforces the
limit, one 420-token request every 30 s with `fast` falling back to the local model
(`python loadtest/daily_tokens.py`):

| Gateway | Requests | Served | Served by Groq | Groq 429s | Served by fallback |
|---|---|---|---|---|---|
| tpd off (before) | 2880 | 2880 | 476 | 1,202 | 2404 |
| tpd on (after) | 2880 | 2880 | 476 | 0 | 2404 |

Every request was served either way, but before, 1,202 of them first made a round trip to Groq just to be
refused, adding that call's latency and counting against the key.

A batch job (the eval, say) can use up a free tier's day before anyone opens the chat page. `limits.reserve`
(`QUOTA_RESERVE`, default 0) keeps that share of each of a provider's limits away from requests sent with
`x-priority: low`; everything else can use all of it. `run_eval.py --low-priority` sends that header. The same
simulated day with 4 in 5 requests from a low-priority batch job and the rest interactive
(`python loadtest/daily_tokens.py --reserve 0.25`):

| Gateway | Interactive requests | Of those served by Groq |
|---|---|---|
| no reserve (before) | 576 | 96 (17%) |
| reserve 25% | 576 | 191 (33%) |

Groq's 200K tokens cover about 476 of these requests a day either way; the reserve decides who gets them. Day tokens are counted per minute with a
running total, in memory and in Redis alike, so a check costs the same however many requests the day holds
(Redis acquire p50 0.93 ms with or without `tpd`).

Use only synthetic data. Some free tiers may train on prompts.

### A local model that is already busy

Ollama on a laptop generates a few answers at a time (`OLLAMA_NUM_PARALLEL`) and queues the rest, so a request
behind a queue waits for every answer ahead of it. `limits.concurrency` caps the calls the gateway keeps open
to a provider (`OLLAMA_CONCURRENCY`, empty = no limit); past it a request waits up to `queue_ms`
(`OLLAMA_QUEUE_MS`, 500) for a slot, then goes down its fallback chain. A stream holds its slot until it ends.
The limit is per gateway process.

Traffic for `local-small` at 2 requests/s for 2 minutes, against a fake Ollama that generates 2 answers at a time
in 1-2 s each (it can serve about 1.33/s), deadline 30 s (`python loadtest/local_concurrency.py`):

| | No limit (before) | Limit 2 (after) |
|---|---|---|
| Requests | 245 | 245 |
| Timed out (504) | 95 | 0 |
| p50 / p95 latency of the rest | 24.7 / 29.9 s | 1.2 / 2.1 s |
| Served locally / by Groq | 150 / 0 | 137 / 108 |
| Shadow cost | $0 | $0.0069 |

The overflow costs Groq quota (and shadow dollars), so set the limit to what the laptop really runs in
parallel, not lower.

### Context windows

A model's `context` is how many tokens it can take in and write out together. A request whose prompt
estimate plus `max_tokens` (256 if unset) won't fit skips that model and goes down its chain; if no model
fits, the answer is 400 `context_length_exceeded`. This matters most for the local model: Ollama gives a
model 4k tokens on a machine with under 24 GB of VRAM and cuts longer prompts off without an error, so the
model quietly answers a different question. `LOCAL_CONTEXT` (4096) should match `OLLAMA_CONTEXT_LENGTH` if
you raised it. The prompt estimate is characters / 4, so a prompt right at the edge can land either side.

1,000 requests for `local-small`, prompts log-normal around 1,500 tokens, `max_tokens` 300
(`python loadtest/context.py`):

| | Context unknown (before) | Context known (after) |
|---|---|---|
| Prompts cut off silently by Ollama | 114 | 0 |
| Served locally / by `fast` | 1,000 / 0 | 886 / 114 |
| Shadow cost | $0 | $0.1212 |

### Prompt caching and shadow cost

Providers cache a repeated prompt prefix and bill it cheaper: Groq at about half price on gpt-oss, Gemini at a
tenth. They say how much was cached in `usage.prompt_tokens_details.cached_tokens`, and the gateway now prices
that part at the model's `price.cached_input` (left out = full price), streamed or not. Cached tokens are
counted on `gateway_tokens_total{direction="cached_input"}`.

An app that sends the same 1,500-token system prompt with every request, against a fake upstream that reports
cache hits the way the providers do (`python loadtest/cached_pricing.py`, 1,000 requests):

| Model | Provider would bill / 1k req | Shadow cost before | Shadow cost after |
|---|---|---|---|
| fast (gpt-oss-20b) | $0.1548 | $0.2673 (+73%) | $0.1548 (0%) |
| strong (Gemini flash-lite) | $0.1292 | $0.5090 (+294%) | $0.1292 (0%) |

Before, shadow cost overstated `strong` nearly four times, and ranked it the more expensive model when, with a
long cached prompt, it is the cheaper one: Gemini's 90% cache discount outweighs its higher list price. The
eval's prompts are too short to be cached (providers cache only prefixes of 128-1,024+ tokens), so its numbers
don't change.

### Cost cap per request

`x-max-cost-usd: 0.0005` skips any model whose worst case for this request (the prompt estimate at the input
price plus `max_tokens` at the output price; 1,024 tokens if the client sent no `max_tokens`) is over the cap,
so the request goes down its fallback chain to one that fits. In a cascade the cap covers all steps together.
If nothing fits, the answer is 400 `cost_cap_exceeded`. A cache hit costs nothing and always fits.

1,000 requests for `strong`, prompts of 50 to 3,000 tokens, `max_tokens` 200 (`python loadtest/cost_cap.py`):

| Cap | Over the cap | Most expensive | Mean | Served by |
|---|---|---|---|---|
| none (before) | 726 | $0.001383 | $0.000705 | strong 1,000 |
| $0.0005 | 0 | $0.000487 | $0.000275 | big-open 836, backup 164 |

The estimate is a worst case, so a request can be sent elsewhere even when the expensive model's actual
answer would have fit.

### Coalescing identical requests

The response cache only helps once the first answer is back. A burst of the same question (a page that asks
it for every visitor, a client that retries, a double click) arrives faster than that, and each request used
to make its own upstream call. Now an identical cacheable request (same model, messages and parameters,
temperature 0 or unset, cache on, not streamed) that arrives while one is in flight waits for it and gets a
copy of its answer, marked `cache_hit` with trace `coalesced:<model>` and no cost. If the first request fails
or is cancelled, the ones waiting make their own attempt instead of sharing its error, and each waits no longer
than its own deadline. It is per process: with several workers, each makes at most one call per burst, then
they share through the Redis cache.

1,000 requests over 10 s, 80% drawn from 40 popular prompts and 20% unique, upstream latency 0.8-2.5 s
(`python loadtest/coalesce.py`):

| | Cache only (before) | Cache + coalescing (after) |
|---|---|---|
| Upstream calls | 367 | 245 |
| Served from cache / coalesced | 633 / 0 | 623 / 132 |
| Shadow cost | $0.1145 | $0.0764 |
| p90 latency | 2.07 s | 1.97 s |

The 245 left are about the floor: 200 unique prompts plus one call per popular prompt. With free-tier
limits of 10-30 requests a minute, 122 fewer calls is also several minutes of quota.

### Stale answers during an outage

Free tiers go down together more often than you'd think: Gemini overloaded at the same time Groq's daily tokens
run out. With `cache.stale_if_error_s` (`CACHE_STALE_IF_ERROR_S`, 0 = off) a cached answer is kept that much
longer past its hour, and served only when no model in the chain can answer, marked `cache_hit` with trace
`stale:<model>`. While any model works, requests never see an old answer. It only covers requests the cache
would take anyway (temperature 0 or unset, not streamed).

A simulated day, one request for `strong` every 10 s, 70% recurring questions, and two 30-minute stretches
when every provider is down (`python loadtest/stale.py`):

| | Off (before) | 1 day (after) |
|---|---|---|
| Requests during the outages | 360 | 360 |
| Answered from the normal cache | 146 | 146 |
| Answered from a stale entry | 0 | 99 |
| Failed (503) | 214 | 115 |

The 115 left are questions nobody had asked in the past day. It is off by default because an answer that
depends on today's data shouldn't be replayed from yesterday; for the classification this gateway runs, it's
safe to turn on.

### Redacting identifiers

With `GATEWAY_REDACT=true`, the gateway masks identifiers in the request's messages before they leave
(`[CARD_1]`, `[EMAIL_1]`, ...) and puts the originals back into the answer, streamed or not, so the client sees
its own data and the provider never does. The same value gets the same placeholder within a request, so the
model can still tell two cards apart. It finds card numbers (Luhn-checked), IBANs (mod-97), Canadian SINs and
US SSNs, emails and North American phone numbers ([`gateway/redact.py`](gateway/redact.py)); counts are on
`gateway_redactions_total` and in the response's `x_gateway.redacted`.

Offline check on seeded synthetic text (`python evals/redaction_check.py`): 1,000 examples of each kind in the
formats people write them, and 9,000 decoys that look numeric but aren't identifiers:

| | Examples | Masked |
|---|---|---|
| Card, email, phone, SIN, SSN, IBAN (each) | 1,000 | 100% |
| Store numbers, amounts, dates, times, postal codes, 8- and 12-digit references | 5,955 | 0% |
| The 300 eval transactions | 300 | 0% |
| Random 16-digit references | 1,022 | 10.3% |
| Random 9-digit references written 3-3-3 | 1,022 | 7.9% |

A random 16-digit number passes the card checksum one time in ten, and a 3-3-3 one the SIN checksum about as
often, so those get masked; that costs nothing, since the answer gets them back. 100% is on the formats the
checker knows, by construction: a name, an address, or a card written as words passes through. It's a
seatbelt for the free tiers, not a reason to send them real data. Masking costs about 8 µs per message.

## Evals

```bash
python evals/generate_dataset.py                       # 300 synthetic transactions (already committed)

# Real providers, in small batches to respect daily caps. Re-run on later days to finish; it resumes.
python evals/run_eval.py --policies fixed rules cascade --limit 50 --sleep 2.5

# Dry run against the mock (needs the loadtest profile, gateway on :8001)
python evals/run_eval.py --gateway http://localhost:8001 --mock

python evals/run_eval.py --report-only                 # print the table from cached results

# Is the cascade's threshold right? Replays cached cascade + fixed results at thresholds 0.5-1.0, offline.
python evals/run_eval.py --sweep
# Rows cached before this existed carry no confidences; re-send those cascade examples once to record them.
python evals/run_eval.py --policies cascade --refresh cascade --limit 50 --sleep 2.5
```

The cascade never trusts an answer cut off by `max_tokens` (finish_reason `length`): reasoning models such as
gpt-oss spend part of the cap thinking, and a truncated answer used to count as confident. The report notes
how many answers each policy had cut off.

The table goes to `evals/results/results.md`.

### Real providers, first 50 examples

fast = gpt-oss-20b on Groq, strong = gemini-3.5-flash-lite, cascade threshold 0.7, `max_tokens` 40. Shadow cost
at paid prices; nothing was paid.

| Policy | n | Accuracy | 95% CI | Shadow cost / 1k req | Escalated to strong |
|---|---|---|---|---|---|
| fixed (always strong) | 50 | 100% | 93-100% | $0.0571 | |
| rules (fast for classify) | 50 | 80% | 67-89% | $0.0355 | |
| cascade, before | 50 | 86% | 74-93% | $0.0392 | 6% |
| cascade, distrusting cut-off answers | 50 | 94% | 84-98% | $0.0513 | 28% |

At 50 examples each accuracy is only known to within about ±10 points (Wilson intervals above), so the
remaining runs to 300 matter. The report prints these intervals, and `--compare` tests a paired difference
(exact McNemar test on the examples one run got right and the other wrong, plus a bootstrap interval for the
change), so a before/after is called a win only when it is unlikely to be chance.

About a fifth of gpt-oss's answers ran out of `max_tokens` while it was still reasoning. The cascade used to
take those half-answers at face value. Now it escalates them, which recovers 8 points of accuracy for 31% more
cost. Replaying the cascade at other thresholds (`--sweep`) changes nothing between 0.5 and 0.9: every answer
that finished reported confidence 0.9 or more, right or wrong, so self-reported confidence doesn't separate
gpt-oss's mistakes, and the threshold stays at 0.7. The remaining gap to fixed is the truncation itself: the
cascade pays for a wasted fast call before every escalation.

### Reasoning budget: room for the fast tier to think

gpt-oss (the `fast` tier) is a reasoning model: it thinks in hidden tokens that come out of `max_tokens`
before it writes the answer. At the eval's `max_tokens` 40, about 22% of its answers ran out mid-thought
and came back empty, so the cascade escalated them. `reasoning_budget` on a model adds that many tokens to
the client's cap for that model only, so the client's cap still means "this long an answer". A cap is a
ceiling, so answers that finish early cost the same; only the ones that need the room use it.

- Config: `models.fast.reasoning_budget` (`FAST_REASONING_BUDGET`, default 0 = off until the real run says otherwise).
- Per request: the `x-reasoning-budget: N` header overrides it (0-4096), for models that have the key.
- `cascade.escalate_above_tokens` (`CASCADE_ESCALATE_ABOVE_TOKENS`, off by default): treat an answer that
  used more than N output tokens as unsure. Long thinking may mark the hard examples, which is the signal
  the cut-offs used to give for free.

```bash
# After: same 50 examples with 200 tokens of room, in its own cache file
python evals/run_eval.py --policies cascade --limit 50 --sleep 2.5 --reasoning-budget 200 \
  --cache evals/results/cache-rb200.jsonl
# Before vs after, paired on the examples both files have
python evals/run_eval.py --compare evals/results/cache.jsonl evals/results/cache-rb200.jsonl --policies cascade
# Would "escalate long answers" beat both? Offline, strong answers taken from the old fixed rows
python evals/run_eval.py --sweep-tokens --cache evals/results/cache-rb200.jsonl --fixed-from evals/results/cache.jsonl
```

Mock check (`mock-reasoner` thinks a median 20 tokens, so ~22% of answers get cut off at 40, like the real
model; n=300 cascade runs, budget 0 vs 200; `MOCK_CASCADE_FIRST=mock-reasoner` on the mock gateway):

| Metric | Budget 0 | Budget 200 | Change |
|---|---|---|---|
| First answer cut off | 22% | 0% | -22 pts |
| Escalated | 22% | 0% | -22 pts |
| Shadow cost / 1k req | $0.0342 | $0.0244 | -29% |
| p95 latency | 1411 ms | 701 ms | -50% |
| Accuracy | 90.7% | 87.3% | -3.3 pts |

The mock shows the plumbing and the trade-off, not the answer: with room, nothing escalates, so cost and
tail latency fall, but every answer now rests on the cheap model. In the mock, thinking length has nothing to
do with being right, so the cut-offs were a random safety net and losing it costs accuracy. On real data the
cut-offs may have been catching the hard examples; the real run (and `--sweep-tokens`) will tell.

**First real run (Dec 16, n=50, budget 200):** cascade accuracy fell from 94.0% to 68.0%, cost fell 58%, and
nothing escalated. The budget wasn't the cause. On 40% of examples `fast` was skipped and its fallback chain
served `local-small` (qwen2.5 1.5B). That model's answers claimed high confidence, so the cascade kept
them. The cascade now escalates whenever a step is served by a weaker (lower-tier) fallback. To keep
the old behaviour, set `cascade.trust_weaker_fallback: true`. The eval report lists why models were
skipped, and `--replay-escalate MODEL` replays this rule on recorded rows offline:

```bash
python evals/run_eval.py --report-only --policies cascade --cache evals/results/cache-rb200.jsonl
python evals/run_eval.py --replay-escalate local-small --cache evals/results/cache-rb200.jsonl \
  --fixed-from evals/results/cache.jsonl
```

On the mock this rule doesn't pay off (n=300 with mock-reasoner 429ing on ~30% of calls: accuracy 94.7%
→ 92.0%, cost +48%). The mock's small model gives low confidence when it's wrong, so the cascade already
escalated those answers. The real local-small gives no such signal, so the replay on real rows is the
measurement that counts.

If a run hit a quota and fell back, repair just those rows on a later day. The examples that already
ran cleanly aren't sent again:

```bash
python evals/run_eval.py --policies rules --redo-fallbacks rules --sleep 7
```

Groq's free tier for gpt-oss-20b is 10 requests a minute and 100 a day (Dec 2026), and the config now
says so (`GROQ_RPM`, `GROQ_RPD`). Keep `--sleep` at 7 or more for policies that use `fast`. The eval stops a
policy once 3 rows in a row fall back for quota (`--stop-on-quota`), so a run that hits the daily cap
doesn't keep going and record skewed rows. Pick it up the next day with `--redo-fallbacks`.

### Pipeline check against the mock provider

These numbers come from the **mock** provider (mock-small is right ~70% of the time, mock-large ~93%), so they
only show the pipeline works. They are not results about real models.

| Policy | n | Accuracy | Shadow cost / 1k req | p50 latency | p95 latency | Models used |
|---|---|---|---|---|---|---|
| fixed (always large) | 150 | 91.3% | $0.0485 | 820 ms | 1579 ms | mock-large 100% |
| rules (small for classify) | 150 | 71.3% | $0.0045 | 315 ms | 734 ms | mock-small 100% |
| cascade (small, escalate if unsure) | 150 | 92.7% | $0.0184 | 399 ms | 1580 ms | mock-small 71%, mock-large 28% |

On the mock, the cascade matches the large model's accuracy at 38% of its cost. The real-provider table
replaces this one once it has been run.

## Streaming

`stream=true` works as with OpenAI: the gateway relays the provider's chunks as they arrive. Fallback and retries
apply until the first byte; after that, a provider failure ends the stream with an error event. The last chunk
carries the `x_gateway` block, including `ttft_ms` (time to first token). Token counts come from the provider's
usage chunk, so shadow cost is the same as unstreamed. The cascade has to read a whole answer before deciding
whether to escalate, so with `stream=true` it answers in one chunk. The web UI streams.

Time to first token through the gateway against the mock (300 ms median latency, `loadtest/ttft.py`, n=100):

| Mode | First token p50 | First token p95 | Full reply p50 |
|---|---|---|---|
| no stream | 292 ms | 577 ms | 292 ms |
| stream | 82 ms | 177 ms | 311 ms |

The mock sends its first token after a quarter of its latency, so this shows the gateway adds little on top of
the provider (about 20 ms to the full reply), not how fast any real model is. Run
`python loadtest/ttft.py --gateway http://localhost:8000 --model fast -n 10` for real numbers.

## Request deadlines

Each provider has its own timeout, but a request that walks a fallback chain could wait out every one of
them in turn. `reliability.deadline_s` (`GATEWAY_DEADLINE_S`, default 90) puts one clock on the whole request:
every upstream call's timeout is cut to the time left, a retry backoff that would overrun is skipped, and when
time is up the gateway answers 504 instead of trying the next model. A client can set its own with
`x-request-timeout: <seconds>`. A call cut short by the deadline isn't held against the provider's circuit
breaker; one that hits the provider's own timeout still is. In a cascade, if the cheap answer is in but there's
no time left to escalate, the cheap answer is returned rather than nothing.

Every provider accepting the call and never answering, a request for `strong` (`python loadtest/deadline.py`,
real time with timeouts scaled down 20x, scaled back here):

| Deadline | Time until the client hears back | Upstream calls |
|---|---|---|
| none (before) | 180 s | 4 |
| 90 s (default) | 90 s | 2 |
| 30 s (`x-request-timeout: 30`) | 30 s | 1 |

The provider timeout is now also enforced on the whole call, not just on each read, so a provider that
trickles bytes can't outlast it.

### Retry budget

Each failed call can be retried twice, which is right for the odd blip and wrong when a provider fails half
its calls: every request then sends it nearly twice the traffic and waits out backoffs. `retry_budget`
(`RETRY_BUDGET`, 0.2) keeps each provider's retries under 20% of its first attempts, with a starting allowance
of 10 so a quiet gateway still retries; past it, a failed call goes straight to the next model. 2,000 requests
for `strong`, 20 at a time, its fallback healthy (`python loadtest/retry_budget.py`):

| Gemini failing | Retries | Calls to Gemini per request | p95 latency | Served by `strong` / fallback |
|---|---|---|---|---|
| 50% | unlimited (before) | 1.67 | 2.42 s | 1,698 / 302 |
| 50% | budget 0.2 | 1.19 | 1.61 s | 1,176 / 824 |
| 10% | unlimited (before) | 1.11 | 1.07 s | 1,998 / 2 |
| 10% | budget 0.2 | 1.11 | 1.11 s | 1,997 / 3 |

Every request was served either way. During the bad stretch more of them go to the fallback (`big-open`, the
same tier), which is the trade: 29% fewer calls into a struggling free tier and a shorter tail. At normal
error rates nothing changes. Set `RETRY_BUDGET=` (empty) to retry every retryable failure as before.

## Hedged requests

Free tiers sometimes sit on a request for seconds before answering. With `hedge` set on a model, a call that
hasn't answered after `after_ms` gets a twin: the same request to `hedge.to` (another model, ideally on another
provider; default the same model). The first answer wins and the other call is cancelled. The hedge has no
fallback chain of its own; the first call keeps its whole chain. Streams aren't hedged, since the first byte
commits to one provider.

```yaml
strong:
  hedge: {after_ms: "${STRONG_HEDGE_AFTER_MS:-}", to: big-open}   # off while empty
```

Every hedge is a second free-tier call, so it's off by default. A cancelled call still counted against its
provider's quota and is charged its prompt tokens in shadow cost, as a provider would bill it. Set `after_ms`
near the model's p95 latency (Grafana, "p95 latency by provider") and about 5% of requests get a twin.
`gateway_hedges_total{winner}` counts which side won; the trace shows a `hedge:` line and a `hedge.won` event.

Measured in-process against the real mock provider (`python loadtest/hedge.py`; median 300 ms with a log-normal
tail; 2,000 requests per setting, 50 at a time, median of 3 alternating rounds):

| Mock upstream | Hedge after | p50 | p95 | p99 | Extra upstream calls |
|---|---|---|---|---|---|
| log-normal tail only | off | 302 ms | 692 ms | 984 ms | 0% |
| log-normal tail only | 500 ms | 303 ms | 662 ms | 830 ms | 15.0% |
| log-normal tail only | 650 ms | 302 ms | 673 ms | 877 ms | 6.1% |
| 2% of calls stall 3 s | off | 301 ms | 754 ms | 3,220 ms | 0% |
| 2% of calls stall 3 s | 500 ms | 307 ms | 701 ms | 905 ms | 16.4% |
| 2% of calls stall 3 s | 650 ms | 309 ms | 745 ms | 1,025 ms | 7.7% |

With only a smooth tail, hedging trims p99 by 11% at 6% more calls; not worth a free-tier quota. Against
stalls, which is what it's for, p99 drops from 3.2 s to about 1 s for under 8% more calls. The mock's delays
are independent per call, the best case for hedging; a real provider that is slow tends to be slow for everyone
at once, which is why the real config hedges `strong` (Gemini) to `big-open` (Groq), a different provider.

### Automatic hedge delay

A fixed `after_ms` is tuned for one latency. When the provider gets slower, far more calls cross it and the
hedge share balloons. `after_ms: auto` (`STRONG_HEDGE_AFTER_MS=auto`) hedges after the model's own recent latency
at `quantile` (default 0.95), measured by the gateway over its last 256 calls to that model, so roughly 5% of
requests are hedged whatever the provider is doing. It doesn't hedge until it has 20 samples, never hedges
sooner than 50 ms, and keeps its samples per process. A first call cancelled because the hedge won is counted
at the time it was cancelled, so slow calls aren't dropped from the window.

Half the run at the mock's usual 300 ms, then the provider twice as slow, 2% of calls stalling 3 s
(`python loadtest/hedge.py --drift --stall-rate 0.02`, 2,000 requests per half):

| Hedge | Provider median | p50 | p99 | Extra upstream calls |
|---|---|---|---|---|
| off | 300 ms | 312 ms | 3,359 ms | 0% |
| off | 600 ms | 603 ms | 3,576 ms | 0% |
| fixed 650 ms | 300 ms | 306 ms | 1,026 ms | 8.1% |
| fixed 650 ms | 600 ms | 600 ms | 1,580 ms | 44.0% |
| auto (p95) | 300 ms | 303 ms | 1,136 ms | 5.5% |
| auto (p95) | 600 ms | 607 ms | 2,260 ms | 6.3% |

Once the provider slowed, the fixed delay hedged 44% of requests, which on a free tier means burning through
the hedge model's quota. Auto stayed at about 6% and still cut p99 by more than a third. It gives up some p99
for that (it now waits for the slower p95 before hedging), which is the right trade when the second call
spends a daily quota.

## Load testing

```bash
docker compose --profile loadtest up -d     # mock provider :9000, mock-only gateway :8001
locust -f loadtest/locustfile.py --host http://localhost:8001 --headless -u 50 -r 10 -t 2m --csv results/load

# Failure injection: 30% of upstream calls return 500
curl -XPOST localhost:9000/admin/config -H 'content-type: application/json' -d '{"error_rate": 0.3}'
```

Smoke run on a laptop (30 users, 30 s, cascade policy, mock latency median 300 ms):

| Scenario | Requests | Client-visible failures | p50 | p95 | p99 |
|---|---|---|---|---|---|
| Healthy upstream | 1,004 | 0% | 370 ms | 1,600 ms | 2,200 ms |
| 30% upstream 500s | 786 | 1.15% | 550 ms | 2,200 ms | 3,600 ms |

With 30% of upstream calls failing, retries and fallback kept client-visible failures to about 1%, at the
price of higher tail latency.

Everything on at once (streaming, Redis with 2 worker processes, tracing to Tempo, reasoning budget available),
50 users for 60 s, cascade policy, same mock: 3,395 requests, 0 failures, p50 370 ms, p95 1,500 ms, p99 2,200 ms.
That matches the single-feature runs above, so the features don't cost more together than apart.

### Request log writes

Every request writes a row to the SQLite request log when it finishes. Each row used to be its own transaction,
synced to disk on commit, one at a time in a worker thread. Now the rows of requests that finish in the same
turn of the event loop share one multi-row INSERT and one commit (a write still returns only once its row is
committed), and the WAL file is synced at checkpoints rather than on every commit; a power cut can lose the
last moments of the log but can't corrupt it. The batch is written on the event loop itself: it takes well
under a millisecond, and handing it to a thread cost more in GIL handoffs than the write did (a first version
that did so dropped end-to-end throughput from about 240 to 165 req/s; this one is back level with it).
5,000 rows from 50 concurrent writers (`python loadtest/request_log.py`, this sandbox's disk):

| | One commit per row (before) | Group commit (after) |
|---|---|---|
| Rows per second | 2,803 | 69,706 |
| Wait per write p50 / p99 | 8.6 / 23.9 ms | 0.35 / 7.8 ms |

At the gateway's own 432 req/s the old log wasn't the limit on this disk, but it was the one part of every
request that waited for the disk, and cloud block volumes sync slower than this one. Run it with
`--dir` on the server's disk to see there.

The log keeps every row unless `GATEWAY_LOG_RETENTION_DAYS` is set; then rows older than that are deleted at
startup and every hour, 5,000 per transaction so request writes don't wait long. SQLite reuses the freed
pages, so the file stops growing rather than shrinking. 90 simulated days at 10,000 requests a day
(`python loadtest/retention.py`):

| | Keep everything (before) | Keep 14 days (after) |
|---|---|---|
| Rows at the end | 900,000 | 140,000 |
| File size | 96.5 MB | 16.1 MB |
| Longest a delete batch held the log | - | 20 ms |

## Shared state across processes

One Python process uses one CPU core, so using a second core (or a second machine) means a second gateway
process. Before this, each process kept its own rate limits, quotas and breakers, so a "60 per minute" limit
became 60 per process. With `REDIS_URL` set they share one count. Every check is a single Redis round trip
running a Lua script, so checking and counting happen in one step and concurrent requests can't all take
the last slot. Quotas now count a request when it is sent rather than when it succeeds, as providers do.
Details in [`gateway/state.py`](gateway/state.py).

Run it yourself with the mock (two worker processes, a 30/min key limit):

```bash
LOADTEST_WORKERS=2 LOADTEST_API_KEY=loadtest-key-0123456789 LOADTEST_RATE_LIMIT_RPM=30 \
  docker compose --profile loadtest up -d --build
python loadtest/shared_state.py ratelimit --key loadtest-key-0123456789   # expect about 30/min
LOADTEST_REDIS_URL= LOADTEST_WORKERS=2 LOADTEST_API_KEY=loadtest-key-0123456789 LOADTEST_RATE_LIMIT_RPM=30 \
  docker compose --profile loadtest up -d   # same, in memory: expect about 60/min
```

Measured with two worker processes, 60 s per run, mock provider at 50 ms, a new connection per request so
requests spread over both processes the way a load balancer would (`loadtest/shared_state.py`,
config `loadtest/shared_state.yaml`):

| Limit | Set to | Before (main) | Redis |
|---|---|---|---|
| Per-key rate limit | 60/min | 120/min let through | 60/min |
| Provider quota | 60/min | 134/min sent to the provider | 60/min |
| Calls to a provider that always fails (breaker opens after 5, probes every 10 s) | | 23 | 13 |

Before, the quota went over even its per-process share (134, not 120) because concurrent requests all passed
the check before any was counted. The breaker numbers are counted at the mock. Before this change `/metrics`
answered from whichever process got the scrape and reported 13 of those 23 failures; with several workers it
now adds every process up (Prometheus multiprocess mode).

What it costs, one process, 3,000 sequential requests through the rules policy with the per-key limit on and
a mock that answers instantly (mean of two runs each):

| | p50 | p95 | p99 |
|---|---|---|---|
| Before (main) | 3.41 ms | 5.04 ms | 6.60 ms |
| In memory (`REDIS_URL` unset) | 2.97 ms | 4.56 ms | 5.95 ms |
| Redis on the same machine | 3.41 ms | 4.97 ms | 6.18 ms |

Redis adds about 0.45 ms per request (three round trips: key limit, breaker, quota). SQLite's WAL mode, turned
on in the same change so several processes can share the request log, saves about as much, so Redis mode costs
the same as before. Under Locust (50 users, mock at 50 ms) p50 went from 68 to 70 ms.

What a second process buys, Locust with 400 users against the mock, Redis on: 1 process served 260 req/s at
p50 1,200 ms; 2 processes served 432 req/s at p50 550 ms, with no failures. That was on a 4-core machine with
Locust and the mock on it too; on a 1-core server a second process gains nothing.

Redis itself used 6 MB of RAM in these runs. It is capped at 64 MB; cache entries expire and are evicted first.
Stopping Redis mid-run didn't fail a request: the gateway logged it, used in-memory state, and went back to
Redis once it was up (`gateway_state_fallbacks_total` counts the switches, `/admin/status` shows `state`).

## Tracing

Every API request can produce an OpenTelemetry trace that shows where its time went and why it was routed
the way it was. A cascade request whose second step fell back, for example:

```
POST /v1/chat/completions                 1.9 s   server span (FastAPI's own), status code
└ route                                   policy=cascade, served_model=strong, attempts=3, shadow_cost_usd
  └ cascade                               events: cascade.step fast confidence=0.40, cascade.escalate fast→strong
    ├ model fast                          served by fast, no fallback
    │ └ chat openai/gpt-oss-20b    0.4 s   gen_ai.* attributes: provider, tokens, finish reason
    └ model strong                        fallback=true, served by big-open
      ├ chat gemini-3.5-flash-lite  ✗      http 500, event retry.backoff 0.25 s
      └ chat openai/gpt-oss-120b   1.1 s
```

Spans follow the OpenTelemetry GenAI conventions (`gen_ai.provider.name`, `gen_ai.request.model`,
`gen_ai.usage.input_tokens`, ...). Prompts and answers are never recorded. Health checks, `/metrics` and the
UI's files are not traced. A client can send a W3C `traceparent` header to join its own trace, and every traced
response carries `x-trace-id`.

Turn it on:

```bash
echo 'OTEL_EXPORTER_OTLP_ENDPOINT=http://tempo:4318' >> .env
docker compose --profile tracing up -d          # adds Grafana Tempo (about 50 MB of RAM)
```

In Grafana, the **LLM Gateway** dashboard lists failed and slow requests as traces, and the latency panel
carries exemplars: hover a dot to jump to that request's trace. Explore → Tempo searches everything else
(TraceQL, e.g. `{span.gateway.fallback = true}`). Traces are kept for 3 days ([`deploy/tempo.yaml`](deploy/tempo.yaml)).
On a small production box, leave the profile and the variable out: with no endpoint set, the gateway records
nothing and the cost is a few no-op calls per request. On a busy box, `OTEL_TRACES_SAMPLER=parentbased_traceidratio` with `OTEL_TRACES_SAMPLER_ARG=0.1`
keeps one trace in ten.

Streamed requests are traced too: the upstream span covers connecting up to the first byte, and the server span
ends with the last chunk. Their token counts arrive at the end of the stream, so they're on the request log and
metrics rather than the `route` span. With `GATEWAY_WORKERS` above 1, metrics come from Prometheus's
multiprocess mode, which keeps no exemplars: traces still work, but the dashboard's latency dots won't link to
them. The default is one worker.

### What tracing costs

Measured in Docker on one machine, cascade policy, Locust with 30 users for 60 s, tracing off and on
alternating, 3 rounds each (median of the rounds shown):

| Mock upstream latency | Tracing | Requests | p50 | p95 | p99 |
|---|---|---|---|---|---|
| 300 ms, long tail (realistic) | off | 2,103 | 380 ms | 1,500 ms | 2,100 ms |
| 300 ms, long tail (realistic) | on | 2,149 | 370 ms | 1,500 ms | 2,100 ms |
| 20 ms, steady (exposes overhead) | off | 5,260 | 29 ms | 85 ms | 100 ms |
| 20 ms, steady (exposes overhead) | on | 5,215 | 33 ms | 93 ms | 120 ms |

With real model latencies the difference is lost in the noise. With a near-instant upstream it shows: about
0.7 ms of extra gateway CPU per request (`python loadtest/trace_overhead.py`, in-process: 2.28 → 3.00 ms mean).

The first version exported spans in the SDK's default batches of 512. Encoding a batch holds Python's GIL, so
it stalled whichever request was running: the gateway's own p99 went from 4 ms to 20 ms in-process, and the
20 ms-mock Locust p99 to 140 ms. Batches of 64 every 0.5 s cost the same in total but stall for less: 7 ms
in-process, 120 ms under Locust.

Tracing also exposed a wasted wait: after the last retry against a failing provider the router still slept a
full backoff before trying the next model. With the default settings (2 retries, 0.25 s base) a dead provider
now fails over 1 s sooner (1.75 s of backoff became 0.75 s).

## Tests

```bash
pytest -q        # 211 tests, no network or keys needed (upstreams are faked with httpx.MockTransport)
TEST_REDIS_URL=redis://localhost:6379/15 pytest -q tests/test_state.py   # the Redis tests on a real Redis, as CI does
ruff check .
```

## Layout

```
gateway/         FastAPI app, router (policies, fallback, retries, reasoning budget), breaker, quota, cache,
                 shared state (Redis), tracing (OpenTelemetry), pricing, metrics, SQLite log,
                 serve.py (multi-process start)
mock_provider/   fake OpenAI-compatible provider with latency / error / rate-limit injection
config/          providers.yaml (real), mock.yaml (load tests and dry runs)
evals/           synthetic dataset generator, eval runner
loadtest/        Locust scenario, time-to-first-token check, tracing overhead benchmark, shared_state.py (limits across
                 processes), daily_tokens.py (a simulated day of Groq quota), hedge.py (hedging vs tail latency),
                 budget.py (per-key budget under load), deadline.py (worst case with hung providers),
                 cached_pricing.py (shadow cost with cached prompts), cost_cap.py (x-max-cost-usd)
deploy/          Prometheus and Tempo config, Grafana provisioning and dashboard
scripts/         build_dashboard.py regenerates the Grafana JSON
```

## Roadmap

Done: streaming with time to first token, shared state in Redis, OpenTelemetry tracing, reasoning budget plumbing.

1. Finish the real-provider eval (300 examples) and replace the mock table.
2. Run the reasoning budget on real providers (`--reasoning-budget 200`, then `--compare` and `--sweep-tokens`)
   and set `FAST_REASONING_BUDGET` from the result.
3. Deploy on Oracle Cloud's free tier ([`deploy/ORACLE.md`](deploy/ORACLE.md)).
4. Kubernetes (k3s + Helm) deploy.
5. A vLLM backend on a rented GPU as one more route; the gateway itself doesn't change.
