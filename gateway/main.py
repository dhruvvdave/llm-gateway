"""FastAPI app: an OpenAI-compatible gateway.

Run with: uvicorn --factory gateway.main:create_app

Point any OpenAI SDK at http://localhost:8000/v1 and use model="auto" (routed by policy) or a logical
model name from config/providers.yaml.

Auth: when GATEWAY_API_KEYS is set, send "Authorization: Bearer <key>" (see gateway/auth.py).
Privacy: GATEWAY_REDACT=true masks card numbers, emails, phone numbers and the like before a prompt leaves
the gateway and restores them in the answer (see gateway/redact.py).

Headers the gateway understands:
    x-routing-policy: fixed | rules | cascade   (overrides the default for model="auto")
    x-task:           task hint for the rules policy, e.g. "classify"
    x-run-tag:        label stored with the request log row (groups eval / load-test runs)
    x-cache: bypass   skip the response cache (evals use this so policies don't share answers)
    x-request-timeout: seconds the whole request may take (0 < s <= 600); 504 if it runs out
    x-max-cost-usd:   the most this request may cost at paid prices; models that could cost more are skipped
    x-priority: low   batch work (evals): leaves each provider's reserved share of quota to interactive traffic
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import metrics
from .auth import PROTECTED_PREFIXES, AuthConfig, Authenticator, _truthy, key_from_headers
from .bodylimit import BodyLimit
from .config import Settings, load_settings
from .pricing import estimate_tokens, shadow_cost
from .providers import ProviderClient, cached_tokens, usage_tokens
from .redact import Redaction, StreamRestorer, redact_messages, restore_body
from .router import MAX_REASONING_BUDGET, NoRouteError, Router, UnknownModelError, prompt_text
from .schemas import ChatRequest
from .state import make_state
from .tracing import FASTAPI_TELEMETRY, current_trace_id, setup_tracing

log = logging.getLogger("gateway")

UI_DIR = Path(__file__).parent / "ui"
MAX_REQUEST_TIMEOUT_S = 600


def openai_error(status: int, message: str, type_: str, details: list[str] | None = None) -> JSONResponse:
    body = {"error": {"message": message, "type": type_}}
    if details:
        body["error"]["details"] = details
    return JSONResponse(status_code=status, content=body)


def body_limit() -> int:
    """GATEWAY_MAX_BODY_BYTES: unset or empty = 4 MiB, 0 = no limit."""
    raw = os.environ.get("GATEWAY_MAX_BODY_BYTES", "").strip()
    return 4 * 1024 * 1024 if raw == "" else int(raw)


def create_app(
    settings: Settings | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    auth: AuthConfig | None = None,
    state=None,
) -> FastAPI:
    """state: shared state from gateway/state.py. Default: Redis if REDIS_URL is set, else this process."""
    settings = settings or load_settings()
    auth = auth or AuthConfig.from_env()
    auth.validate()
    state = state or make_state()
    authenticator = Authenticator(auth, state.rate_limiter(auth.rate_limit_rpm))
    spend = state.spend() if auth.daily_budget_usd > 0 else None
    redact = _truthy(os.environ.get("GATEWAY_REDACT"))
    if not auth.enabled:
        log.warning("GATEWAY_API_KEYS is empty: anyone who can reach this gateway can use it")
    tracer_provider = setup_tracing()  # None unless OTEL_EXPORTER_OTLP_ENDPOINT is set

    async def prune_log(request_log, days: float, every_s: float = 3600) -> None:
        """Keep the request log to the last `days`: at startup, then hourly. Free pages are reused, so the
        file stops growing instead of shrinking."""
        while True:
            try:
                n = await request_log.prune(time.time() - days * 86400)
                if n:
                    log.info("request log: deleted %d rows older than %g days", n, days)
            except Exception:
                log.exception("request log prune failed")
            await asyncio.sleep(every_s)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from .storage import RequestLog

        client = httpx.AsyncClient(transport=transport, limits=httpx.Limits(max_connections=200))
        app.state.shared = state
        app.state.router = Router(settings, ProviderClient(client), state)
        app.state.log = RequestLog(settings.db_path)
        pruner = None
        if settings.log_retention_days > 0:
            pruner = asyncio.create_task(prune_log(app.state.log, settings.log_retention_days))
        info = await state.status()
        if info.get("redis_ok") is False:
            log.warning("REDIS_URL is set but Redis isn't answering; using in-process state until it does")
        else:
            log.info("shared state: %s", info["backend"])
        yield
        if pruner is not None:
            pruner.cancel()
        await client.aclose()
        await state.close()
        app.state.log.close()
        if tracer_provider is not None:
            tracer_provider.force_flush(timeout_millis=2000)

    app = FastAPI(title="llm-gateway", version="0.1.0", lifespan=lifespan, telemetry=FASTAPI_TELEMETRY)

    @app.middleware("http")
    async def edge(request: Request, call_next):
        response = await require_key(request, call_next)
        # Hand the trace id back, so a slow or failed request can be looked up in Jaeger. Refused requests
        # get it too. No header when tracing is off.
        if trace_id := current_trace_id():
            response.headers["x-trace-id"] = trace_id
        return response

    async def require_key(request: Request, call_next):
        request.state.kid = "open"  # without keys, every client shares one budget
        if auth.enabled and request.url.path.startswith(PROTECTED_PREFIXES):
            kid = authenticator.check_key(
                key_from_headers(request.headers.get("authorization"), request.headers.get("x-api-key"))
            )
            if kid is None:
                metrics.AUTH_FAILURES.inc()
                resp = openai_error(401, "missing or invalid API key", "authentication_error")
                resp.headers["www-authenticate"] = "Bearer"
                return resp
            if request.url.path == "/v1/chat/completions" and (wait := await authenticator.retry_after(kid)):
                metrics.CLIENT_RATE_LIMITED.inc()
                resp = openai_error(429, "rate limit for this API key reached; slow down", "rate_limit_error")
                resp.headers["retry-after"] = str(int(wait) + 1)
                return resp
            request.state.kid = kid
        if spend is not None and request.url.path == "/v1/chat/completions":
            spent = await spend.spent(request.state.kid)
            if spent >= auth.daily_budget_usd:
                metrics.CLIENT_OVER_BUDGET.inc()
                resp = openai_error(
                    429, f"daily budget for this API key reached (${auth.daily_budget_usd:g} at paid prices); "
                         "it resets at 00:00 UTC", "budget_exceeded")
                resp.headers["retry-after"] = str(int(spend.seconds_to_reset()) + 1)
                return resp
            request.state.budget_left = auth.daily_budget_usd - spent
            request.state.budget_low = auth.downgrade_at is not None and spent >= auth.downgrade_at * auth.daily_budget_usd
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # OpenAI SDKs expect {"error": {...}}, not FastAPI's {"detail": [...]}.
        details = [f"{'.'.join(str(x) for x in e['loc'][1:])}: {e['msg']}" for e in exc.errors()]
        return openai_error(400, "invalid request body", "invalid_request_error", details)

    app.mount("/ui", StaticFiles(directory=UI_DIR, html=True), name="ui")
    # Outermost, so an oversized body is refused before anything reads it.
    app.add_middleware(BodyLimit, max_bytes=body_limit())

    @app.get("/", include_in_schema=False)
    async def index():
        return RedirectResponse("/ui/")

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/metrics")
    async def prometheus_metrics(request: Request):
        data, media_type = metrics.exposition(request.headers.get("accept"))
        return Response(data, media_type=media_type)

    @app.get("/v1/models")
    async def list_models():
        data = [{"id": "auto", "object": "model", "owned_by": "gateway"}]
        data += [
            {"id": m.name, "object": "model", "owned_by": m.provider,
             "available": settings.providers[m.provider].configured}
            for m in settings.models.values()
        ]
        return {"object": "list", "data": data}

    @app.get("/admin/status")
    async def status(request: Request):
        r: Router = request.app.state.router
        return {
            "default_policy": r.default_policy(),
            "state": await request.app.state.shared.status(),
            "providers": {
                name: {
                    "configured": p.configured,
                    "breaker": (await r.breakers[name].state()).value,
                    "quota": await r.quotas[name].snapshot(),
                }
                for name, p in settings.providers.items()
            },
        }

    @app.get("/admin/usage")
    async def usage(request: Request, hours: float = 24):
        """Per key over the last `hours`: requests, errors, cache hits, tokens, shadow cost; and with daily
        budgets on, what each key has spent today (UTC) and has left. Keys are shown by their hash label."""
        if not 0 < hours <= 24 * 90:
            return openai_error(400, "hours must be above 0 and at most 2160", "invalid_request_error")
        rows = await asyncio.to_thread(request.app.state.log.usage, time.time() - hours * 3600)
        if spend is not None:
            for row in rows:
                spent = await spend.spent(row["key_id"])
                row["budget_usd"] = auth.daily_budget_usd
                row["spent_today_usd"] = round(spent, 6)
                row["budget_left_usd"] = round(max(0.0, auth.daily_budget_usd - spent), 6)
        return {"hours": hours, "keys": rows}

    def gateway_info(res) -> dict:
        info = {
            "policy": res.policy,
            "requested_model": res.requested_model,
            "served_model": res.served_model,
            "provider": res.provider,
            "attempts": res.attempts,
            "cache_hit": res.cache_hit,
            "latency_ms": round(res.latency_ms, 1),
            "shadow_cost_usd": res.shadow_cost_usd,
            "trace": res.trace,
        }
        if res.ttft_ms is not None:
            info["ttft_ms"] = round(res.ttft_ms, 1)
        return info

    baseline = settings.models.get(settings.routing.get("baseline_model") or "")

    async def record(request: Request, res, run_tag: str | None, status: str = "ok", error: str | None = None,
                     exemplar: dict | None = None):
        metrics.REQUESTS.labels(res.policy, res.served_model, res.provider, status).inc()
        if status == "ok":
            # The trace id as an exemplar links a latency point on the dashboard to its trace.
            exemplar = exemplar or metrics.exemplar()
            metrics.LATENCY.labels(res.served_model, res.provider).observe(res.latency_ms / 1000, exemplar=exemplar)
            if res.ttft_ms is not None:
                metrics.TTFT.labels(res.served_model, res.provider).observe(res.ttft_ms / 1000, exemplar=exemplar)
        metrics.TOKENS.labels(res.served_model, "input").inc(res.prompt_tokens)
        metrics.TOKENS.labels(res.served_model, "output").inc(res.completion_tokens)
        if res.cached_tokens:
            metrics.TOKENS.labels(res.served_model, "cached_input").inc(res.cached_tokens)
        metrics.SHADOW_COST.labels(res.served_model).inc(res.shadow_cost_usd)
        if baseline is not None:
            # The same tokens priced at the baseline model: what routing (and the cache) saved. An estimate,
            # since another model would have written a different number of tokens.
            metrics.BASELINE_COST.labels(res.policy).inc(shadow_cost(baseline, res.prompt_tokens, res.completion_tokens))
        if spend is not None:
            await spend.add(getattr(request.state, "kid", "open"), res.shadow_cost_usd)
        await request.app.state.log.write(
            policy=res.policy, requested_model=res.requested_model, served_model=res.served_model,
            provider=res.provider, status=status, attempts=res.attempts, cache_hit=int(res.cache_hit),
            latency_ms=res.latency_ms, ttft_ms=res.ttft_ms, prompt_tokens=res.prompt_tokens,
            completion_tokens=res.completion_tokens, shadow_cost_usd=res.shadow_cost_usd, run_tag=run_tag, error=error,
            key_id=getattr(request.state, "kid", None),
        )

    @app.post("/v1/chat/completions")
    async def chat_completions(
        req: ChatRequest,
        request: Request,
        x_routing_policy: str | None = Header(default=None),
        x_task: str | None = Header(default=None),
        x_run_tag: str | None = Header(default=None),
        x_cache: str | None = Header(default=None),
        x_reasoning_budget: str | None = Header(default=None),
        x_request_timeout: str | None = Header(default=None),
        x_max_cost_usd: str | None = Header(default=None),
        x_priority: str | None = Header(default=None),
    ):
        if x_priority is not None and x_priority not in ("low", "normal"):
            return openai_error(400, "x-priority must be low or normal", "invalid_request_error")
        max_cost = None
        if x_max_cost_usd is not None:
            try:
                max_cost = float(x_max_cost_usd)
            except ValueError:
                max_cost = -1.0
            if not max_cost >= 0:
                return openai_error(400, "x-max-cost-usd must be a number of dollars, 0 or more", "invalid_request_error")
        deadline = None
        if x_request_timeout is not None:
            try:
                deadline = float(x_request_timeout)
            except ValueError:
                deadline = -1.0
            if not 0 < deadline <= MAX_REQUEST_TIMEOUT_S:
                return openai_error(
                    400, f"x-request-timeout must be a number of seconds above 0 and at most {MAX_REQUEST_TIMEOUT_S}",
                    "invalid_request_error",
                )
        budget = None
        if x_reasoning_budget is not None:
            try:
                budget = int(x_reasoning_budget)
            except ValueError:
                budget = -1
            if not 0 <= budget <= MAX_REASONING_BUDGET:
                return openai_error(
                    400, f"x-reasoning-budget must be a whole number from 0 to {MAX_REASONING_BUDGET}",
                    "invalid_request_error",
                )

        router: Router = request.app.state.router
        payload = req.model_dump(exclude_none=True)
        payload.pop("stream", None)
        # Newer OpenAI SDKs send instructions as role "developer". Groq, Gemini and Ollama's OpenAI-compatible
        # endpoints don't all know it; to them it's a system message.
        payload["messages"] = [{**m, "role": "system"} if m.get("role") == "developer" else m
                               for m in payload["messages"]]
        policy_label = x_routing_policy or (router.default_policy() if req.model == "auto" else "direct")
        downgraded = False
        if req.model == "auto" and getattr(request.state, "budget_low", False) and settings.routing.get("budget_model"):
            # This key is near its daily budget: stretch what's left on the cheapest model. An explicit
            # model name is the client's choice and is left alone.
            payload["model"] = settings.routing["budget_model"]
            policy_label, downgraded = "budget", True
            metrics.BUDGET_DOWNGRADES.inc()
        redaction = Redaction()
        if redact:
            payload["messages"], redaction = redact_messages(payload["messages"])
            for kind, n in redaction.counts.items():
                metrics.REDACTIONS.labels(kind).inc(n)

        try:
            res = await router.route(
                payload, policy=x_routing_policy, task=x_task, use_cache=x_cache != "bypass", stream=req.stream,
                reasoning_budget=budget, deadline_s=deadline, max_cost_usd=max_cost, priority=x_priority,
            )
        except UnknownModelError as e:
            return openai_error(404, f"unknown model {e}; see GET /v1/models", "invalid_request_error")
        except ValueError as e:
            return openai_error(400, str(e), "invalid_request_error")
        except NoRouteError as e:
            metrics.REQUESTS.labels(policy_label, "none", "none", "error").inc()
            await request.app.state.log.write(
                policy=policy_label, requested_model=req.model, served_model=None, provider=None, status="error",
                attempts=len(e.errors), cache_hit=0, latency_ms=0.0, prompt_tokens=0, completion_tokens=0,
                shadow_cost_usd=0.0, run_tag=x_run_tag, error="; ".join(e.errors)[:2000],
                key_id=getattr(request.state, "kid", None),
            )
            if e.deadline:
                metrics.DEADLINE_EXCEEDED.inc()
                return openai_error(504, str(e), "timeout", e.errors)
            if max_cost is not None and any("cost cap" in err for err in e.errors):
                return openai_error(400, f"no model can serve this request within x-max-cost-usd ${max_cost:g}",
                                    "cost_cap_exceeded", e.errors)
            if e.errors and all("context window" in err for err in e.errors):
                return openai_error(400, "the prompt is too long for every model that could serve it",
                                    "context_length_exceeded", e.errors)
            return openai_error(503, str(e), "upstream_unavailable", e.errors)

        if downgraded:
            res.policy, res.requested_model = "budget", "auto"
            res.trace = [*res.trace, f"budget_low:{settings.routing['budget_model']}"]
        headers = {"x-gateway-model": res.served_model, "x-gateway-policy": res.policy}
        if (left := getattr(request.state, "budget_left", None)) is not None:
            # What was left before this request; a stream's cost is only known at its end.
            left -= 0 if req.stream else res.shadow_cost_usd
            headers["x-gateway-budget-remaining-usd"] = f"{max(0.0, left):.6f}"
        if req.stream:
            if res.stream is not None:
                gen = relay_stream(request, res, x_run_tag, payload["messages"], redaction)
            else:
                res.body = restore_body(res.body, redaction)
                gen = replay_as_stream(request, res, x_run_tag)
            return StreamingResponse(gen, media_type="text/event-stream", headers={**headers, "cache-control": "no-cache"})

        await record(request, res, x_run_tag)
        body = restore_body(dict(res.body), redaction)
        body["model"] = res.served_model
        body["x_gateway"] = gateway_info(res)
        if redaction.counts:
            body["x_gateway"]["redacted"] = redaction.counts
        return JSONResponse(body, headers=headers)

    def sse(obj) -> str:
        return f"data: {json.dumps(obj, separators=(',', ':'))}\n\n"

    async def replay_as_stream(request: Request, res, run_tag: str | None):
        """A result that couldn't be streamed (the cascade judges whole answers) sent as one SSE chunk,
        so clients that asked for a stream still get one. Its time to first token is its full latency."""
        res.ttft_ms = res.latency_ms
        await record(request, res, run_tag)
        body = res.body
        base = {"id": body.get("id", "gw"), "object": "chat.completion.chunk", "created": body.get("created", 0),
                "model": res.served_model}
        for i, choice in enumerate(body.get("choices") or []):
            msg = choice.get("message") or {}
            delta = {"role": "assistant", "content": msg.get("content") or ""}
            yield sse({**base, "choices": [{"index": i, "delta": delta, "finish_reason": choice.get("finish_reason")}]})
        yield sse({**base, "choices": [], "usage": body.get("usage"), "x_gateway": gateway_info(res)})
        yield "data: [DONE]\n\n"

    async def settle_stream(router: Router, res, error: str | None, request: Request, run_tag: str | None, status: str,
                            exemplar: dict | None):
        """After a stream ends: correct the quota reservation made when it opened (worst case: prompt
        estimate + max_tokens) to what it really used, count a broken stream against the breaker, log it."""
        await router.quotas[res.provider].add_tokens(res.prompt_tokens + res.completion_tokens - res.quota_reserved)
        if error:
            await router.breakers[res.provider].record_failure()
        await record(request, res, run_tag, status, error, exemplar)

    async def relay_stream(request: Request, res, run_tag: str | None, messages: list[dict],
                           redaction: Redaction | None = None):
        """Pass the upstream SSE stream through, chunk by chunk, measuring time to first token and
        collecting usage for shadow cost. Ends with a chunk carrying the x_gateway block."""
        router: Router = request.app.state.router
        model = settings.models[res.served_model]
        started = time.perf_counter() - res.latency_ms / 1000  # latency_ms so far = routing + connect
        prompt_estimate = estimate_tokens(prompt_text(messages))
        text, usage, error, done, client_gone = [], None, None, False, False
        restorer = StreamRestorer(redaction) if redaction is not None and redaction.originals else None
        try:
            async for line in res.stream.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    done = True
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if "error" in chunk:
                    error = str(chunk["error"])[:500]
                    break
                usage = chunk.get("usage") or (chunk.get("x_groq") or {}).get("usage") or usage
                chunk.pop("x_groq", None)
                for choice in chunk.get("choices") or []:
                    if piece := (choice.get("delta") or {}).get("content"):
                        if res.ttft_ms is None:
                            res.ttft_ms = (time.perf_counter() - started) * 1000
                        text.append(piece)
                        if restorer is not None:
                            choice["delta"]["content"] = restorer.feed(piece)
                chunk["model"] = res.served_model
                yield sse(chunk)
            done = done or error is None
        except httpx.HTTPError as e:
            error = f"{res.provider}: stream broke: {type(e).__name__} {e}"
        except (GeneratorExit, asyncio.CancelledError):
            client_gone = True  # the client stopped reading; not the provider's fault
            raise
        finally:
            await res.stream.aclose()
            if res.release is not None:
                res.release()  # the provider's concurrency slot, held while it generated
            res.latency_ms = (time.perf_counter() - started) * 1000
            if usage:
                res.prompt_tokens, res.completion_tokens = usage_tokens(usage)
                res.cached_tokens = cached_tokens(usage)
            else:  # provider sent no usage: estimate, so shadow cost isn't silently zero
                res.prompt_tokens = prompt_estimate
                res.completion_tokens = estimate_tokens("".join(text))
            res.shadow_cost_usd = shadow_cost(model, res.prompt_tokens, res.completion_tokens, res.cached_tokens)
            status = "ok" if done and not error else ("cancelled" if client_gone else "error")
            # The client may have gone away; don't await anything it could cancel.
            asyncio.get_running_loop().create_task(
                settle_stream(router, res, error, request, run_tag, status, metrics.exemplar())
            )
        if restorer is not None and (rest := restorer.flush()):
            yield sse({"id": "gw", "object": "chat.completion.chunk", "created": int(time.time()),
                       "model": res.served_model, "choices": [{"index": 0, "delta": {"content": rest}}]})
        if error:
            yield sse({"error": {"message": error, "type": "upstream_error"}})
        else:
            yield sse({"id": "gw", "object": "chat.completion.chunk", "created": int(time.time()),
                       "model": res.served_model, "choices": [], "x_gateway": gateway_info(res)})
        yield "data: [DONE]\n\n"

    return app

