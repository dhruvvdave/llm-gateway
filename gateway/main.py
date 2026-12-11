"""FastAPI app: an OpenAI-compatible gateway.

Run with: uvicorn --factory gateway.main:create_app

Point any OpenAI SDK at http://localhost:8000/v1 and use model="auto" (routed by policy) or a logical
model name from config/providers.yaml.

Auth: when GATEWAY_API_KEYS is set, send "Authorization: Bearer <key>" (see gateway/auth.py).

Headers the gateway understands:
    x-routing-policy: fixed | rules | cascade   (overrides the default for model="auto")
    x-task:           task hint for the rules policy, e.g. "classify"
    x-run-tag:        label stored with the request log row (groups eval / load-test runs)
    x-cache: bypass   skip the response cache (evals use this so policies don't share answers)
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, generate_latest, multiprocess

from . import metrics
from .auth import PROTECTED_PREFIXES, AuthConfig, Authenticator, key_from_headers
from .config import Settings, load_settings
from .providers import ProviderClient
from .router import NoRouteError, Router, UnknownModelError
from .schemas import ChatRequest
from .state import make_state

log = logging.getLogger("gateway")

UI_DIR = Path(__file__).parent / "ui"


def openai_error(status: int, message: str, type_: str, details: list[str] | None = None) -> JSONResponse:
    body = {"error": {"message": message, "type": type_}}
    if details:
        body["error"]["details"] = details
    return JSONResponse(status_code=status, content=body)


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
    if not auth.enabled:
        log.warning("GATEWAY_API_KEYS is empty: anyone who can reach this gateway can use it")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        from .storage import RequestLog

        client = httpx.AsyncClient(transport=transport, limits=httpx.Limits(max_connections=200))
        app.state.shared = state
        app.state.router = Router(settings, ProviderClient(client), state)
        app.state.log = RequestLog(settings.db_path)
        info = await state.status()
        if info.get("redis_ok") is False:
            log.warning("REDIS_URL is set but Redis isn't answering; using in-process state until it does")
        else:
            log.info("shared state: %s", info["backend"])
        yield
        await client.aclose()
        await state.close()
        app.state.log.close()

    app = FastAPI(title="llm-gateway", version="0.1.0", lifespan=lifespan)

    @app.middleware("http")
    async def require_key(request: Request, call_next):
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
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # OpenAI SDKs expect {"error": {...}}, not FastAPI's {"detail": [...]}.
        details = [f"{'.'.join(str(x) for x in e['loc'][1:])}: {e['msg']}" for e in exc.errors()]
        return openai_error(400, "invalid request body", "invalid_request_error", details)

    app.mount("/ui", StaticFiles(directory=UI_DIR, html=True), name="ui")

    @app.get("/", include_in_schema=False)
    async def index():
        return RedirectResponse("/ui/")

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.get("/metrics")
    async def prometheus_metrics():
        if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):  # several workers (gateway/serve.py): add them all up
            registry = CollectorRegistry()
            multiprocess.MultiProcessCollector(registry)
            return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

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

    @app.post("/v1/chat/completions")
    async def chat_completions(
        req: ChatRequest,
        request: Request,
        x_routing_policy: str | None = Header(default=None),
        x_task: str | None = Header(default=None),
        x_run_tag: str | None = Header(default=None),
        x_cache: str | None = Header(default=None),
    ):
        if req.stream:
            return openai_error(400, "streaming is not supported yet; send stream=false", "invalid_request_error")

        router: Router = request.app.state.router
        payload = req.model_dump(exclude_none=True)
        policy_label = x_routing_policy or (router.default_policy() if req.model == "auto" else "direct")

        try:
            res = await router.route(payload, policy=x_routing_policy, task=x_task, use_cache=x_cache != "bypass")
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
            )
            return openai_error(503, str(e), "upstream_unavailable", e.errors)

        metrics.REQUESTS.labels(res.policy, res.served_model, res.provider, "ok").inc()
        metrics.LATENCY.labels(res.served_model, res.provider).observe(res.latency_ms / 1000)
        metrics.TOKENS.labels(res.served_model, "input").inc(res.prompt_tokens)
        metrics.TOKENS.labels(res.served_model, "output").inc(res.completion_tokens)
        metrics.SHADOW_COST.labels(res.served_model).inc(res.shadow_cost_usd)

        await request.app.state.log.write(
            policy=res.policy, requested_model=res.requested_model, served_model=res.served_model,
            provider=res.provider, status="ok", attempts=res.attempts, cache_hit=int(res.cache_hit),
            latency_ms=res.latency_ms, prompt_tokens=res.prompt_tokens, completion_tokens=res.completion_tokens,
            shadow_cost_usd=res.shadow_cost_usd, run_tag=x_run_tag, error=None,
        )

        body = dict(res.body)
        body["model"] = res.served_model
        body["x_gateway"] = {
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
        return JSONResponse(body, headers={"x-gateway-model": res.served_model, "x-gateway-policy": res.policy})

    return app

