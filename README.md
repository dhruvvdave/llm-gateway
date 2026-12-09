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
 (OpenAI    │        → retries w/ backoff → response cache → shadow cost → SQLite log   │ ──► Groq free tier
  SDK)      └───────────────────────────────┬───────────────────────────────────────────┘ ──► Gemini free tier
                                            │ /metrics                                     ──► OpenRouter :free
                                     Prometheus → Grafana                                  ──► mock (load tests)
```

## What it does

| Area | Details |
|---|---|
| API | `POST /v1/chat/completions` and `GET /v1/models`, OpenAI-compatible. Use `model="auto"` or a logical model name. |
| Routing policies | **fixed** (always one model), **rules** (by prompt length and task), **cascade** (cheap model first, escalate when its answer reports low confidence). |
| Reliability | Timeouts, retries with exponential backoff on 5xx/network errors only, fallback chains per model, a per-provider circuit breaker with half-open probes. |
| Quota-aware routing | Tracks each provider's RPM, RPD and TPM in sliding windows and routes around a provider *before* it would 429. A real 429 puts the provider on cooldown for its `Retry-After`. |
| Cost | Shadow cost per request from `config/providers.yaml` prices. A cascade is charged for every step it ran. |
| Cache | LRU + TTL cache for deterministic requests (temperature 0 or unset). `x-cache: bypass` skips it. |
| Observability | Prometheus metrics and a provisioned Grafana dashboard: throughput, error rate, p50/p95/p99, shadow cost, cache hit ratio, fallbacks, escalations, breaker state, quota skips. |
| Web UI | A dark chat page at http://localhost:8000. The ⋯ menu picks Auto, Auto with a policy, or one model. Each reply shows the served model, latency and shadow cost, with provider, tokens and routing trace one click away. Plain HTML/CSS/JS served by the gateway, no build step. |
| Request log | One SQLite row per request (policy, model, provider, attempts, tokens, cost, latency, run tag). |
| Evals | 300 synthetic bank transactions in 12 categories; a script that scores each policy on accuracy, cost and latency, caching results so daily caps are never paid twice. |
| Load testing | Locust against a mock provider with configurable latency, error rate and rate limiting, so free tiers are never hammered. |

## Quick start

```bash
cp .env.example .env          # add whichever free keys you have; providers without a key are skipped
docker compose up -d          # gateway :8000, Ollama :11434, Prometheus :9090, Grafana :3000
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
`x-run-tag` (label in the request log), `x-cache: bypass`.

Open http://localhost:8000 to chat through the gateway. Requests from the page carry the run tag `ui`, so you
can leave them out of eval results.

Grafana is at http://localhost:3000 (dashboard **LLM Gateway**). Provider health, breaker state and quota use
are at `GET /admin/status`.

### Without Docker

```bash
python -m venv .venv && . .venv/bin/activate && pip install -e '.[dev]'
GATEWAY_CONFIG=config/providers.yaml OLLAMA_BASE_URL=http://localhost:11434/v1 \
  uvicorn --factory gateway.main:create_app --port 8000
```

## Access keys and public deploy

On your laptop the gateway is open. Anywhere else, set `GATEWAY_API_KEYS` (comma-separated, 16+ characters
each) and clients must send `Authorization: Bearer <key>` (the OpenAI SDK's `api_key` does this). The web UI
asks for the key once and remembers it. `GATEWAY_RATE_LIMIT_RPM` caps chat requests per key so a leaked key
can't drain the free tiers behind the gateway. `/health`, `/metrics` and the UI's static files stay open.

[`docker-compose.prod.yml`](docker-compose.prod.yml) is the public setup: Caddy with automatic HTTPS in front,
the gateway refusing to start without keys, `/metrics` blocked from outside, Grafana and Prometheus on
localhost only (with a password). [`deploy/ORACLE.md`](deploy/ORACLE.md) walks through putting it on Oracle
Cloud's free tier step by step, including a 1 GB fallback without the local model or Grafana.

## Models and limits

Everything lives in [`config/providers.yaml`](config/providers.yaml): providers, free-tier limits, logical
models (`local-small`, `fast`, `strong`, `big-open`, `backup`), their paid prices for shadow cost, fallback
chains and policy settings. **Free-tier limits and model IDs drift**; check each provider's console and
edit the YAML, not the code.

Use only synthetic data. Some free tiers may train on prompts.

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

## Tests

```bash
pytest -q        # 53 tests, no network or keys needed (upstreams are faked with httpx.MockTransport)
ruff check .
```

## Layout

```
gateway/         FastAPI app, router (policies, fallback, retries), breaker, quota, cache, pricing, metrics, SQLite log
mock_provider/   fake OpenAI-compatible provider with latency / error / rate-limit injection
config/          providers.yaml (real), mock.yaml (load tests and dry runs)
evals/           synthetic dataset generator, eval runner
loadtest/        Locust scenario
deploy/          Prometheus config, Grafana provisioning and dashboard
scripts/         build_dashboard.py regenerates the Grafana JSON
```

## Roadmap

1. Run the eval on real free tiers and replace the mock table with real numbers.
2. Streaming (`stream=true`) with time-to-first-token metrics.
3. Move quota and cache state to Redis so several gateway replicas share them.
4. OpenTelemetry traces per request.
5. Kubernetes (k3s + Helm) deploy.
6. A vLLM backend on a rented GPU as one more route; the gateway itself doesn't change.
