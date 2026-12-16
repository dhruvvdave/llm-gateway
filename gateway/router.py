"""Routing policies, fallback chains, retries, breakers and quotas.

Request flow:
    choose policy -> pick first model -> call_with_fallback(model)
        for each candidate (model, then its fallbacks):
            skip if provider unconfigured / breaker open / out of quota
            try up to 1 + retries times with backoff on retryable errors
    cascade only: if the cheap answer looks unsure, run call_with_fallback on the next step.
    deadline (reliability.deadline_s, or the x-request-timeout header): one clock for the whole request.
    Every upstream call's timeout is cut to the time left, backoffs that would overrun are skipped, and when
    time is up the request fails with "deadline exceeded" instead of walking the rest of the chain.
    hedging (per model, off by default): if a model hasn't answered after hedge.after_ms, the same request
    also goes to hedge.to, and the first answer wins; the other call is cancelled.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from dataclasses import dataclass, field, replace
from typing import Any

from opentelemetry.trace import SpanKind

from . import metrics
from .breaker import State
from .cache import ResponseCache
from .config import ModelConfig, Settings
from .limiter import ConcurrencyLimit, RetryBudget
from .pricing import estimate_tokens, shadow_cost
from .providers import ProviderClient, ProviderError, UpstreamResult
from .state import LocalState
from .tracing import event, fail, set_attrs, tracer

POLICIES = ("fixed", "rules", "cascade")
ASSUMED_MAX_TOKENS = 1024  # answer length assumed for a cost cap when the client sent no max_tokens
HEDGE_WINDOW = 256  # latencies kept per model for automatic hedging
HEDGE_MIN_SAMPLES = 20  # no automatic hedging until this many
HEDGE_MIN_MS = 50.0
MAX_REASONING_BUDGET = 4096


class NoRouteError(Exception):
    """Every candidate model was unavailable or failed."""

    def __init__(self, message: str, errors: list[str], deadline: bool = False):
        super().__init__(message)
        self.errors = errors
        self.deadline = deadline  # True if the request ran out of time rather than out of models


class UnknownModelError(Exception):
    pass


@dataclass
class RouteResult:
    body: dict[str, Any]
    policy: str
    requested_model: str
    served_model: str
    provider: str
    attempts: int
    cache_hit: bool
    prompt_tokens: int
    completion_tokens: int
    shadow_cost_usd: float
    latency_ms: float = 0.0
    trace: list[str] = field(default_factory=list)
    ttft_ms: float | None = None  # time to first token, streamed requests only
    stream: Any = None  # an open upstream httpx.Response when the request is streamed; the caller reads it
    quota_reserved: int = 0  # tokens counted against the quota when a stream opened, corrected at its end
    release: Any = None  # a streamed result's provider slot: call when the stream ends
    cached_tokens: int = 0  # prompt tokens served from the provider's prompt cache


def prompt_text(messages: list[dict]) -> str:
    parts = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, str):
            parts.append(c)
        elif isinstance(c, list):  # multimodal parts
            parts.extend(p.get("text", "") for p in c if isinstance(p, dict))
    return "\n".join(parts)


_HEDGES = re.compile(r"\b(not sure|unsure|i don't know|i do not know|cannot determine|can't determine|unclear)\b", re.IGNORECASE)


def answer_confidence(body: dict) -> float:
    """Confidence of an answer, used by the cascade policy.

    0. An answer cut off by max_tokens (finish_reason "length") is not trusted, whatever it says. Reasoning
       models spend part of max_tokens thinking, so a short cap can leave a half-written answer.
    1. If the answer is JSON with a numeric "confidence" field, use it (the eval prompts ask for this).
    2. Otherwise fall back to a hedge-phrase heuristic.
    """
    try:
        choice = body["choices"][0]
        content = choice["message"]["content"] or ""
    except (KeyError, IndexError, TypeError):
        return 0.0
    if choice.get("finish_reason") == "length":
        return 0.0
    match = re.search(r"\{.*\}", content, re.DOTALL)
    if match:
        try:
            conf = json.loads(match.group(0)).get("confidence")
            if isinstance(conf, (int, float)):
                return max(0.0, min(1.0, float(conf)))
        except (json.JSONDecodeError, AttributeError):
            pass
    if not content.strip():
        return 0.0
    return 0.3 if _HEDGES.search(content) else 0.9


def apply_reasoning_budget(model: ModelConfig, payload: dict) -> tuple[dict, int]:
    """The payload to send to `model`, and the reasoning budget added to its token cap.

    Reasoning models (gpt-oss, say) spend hidden thinking tokens out of max_tokens before they write the
    answer, so a cap sized for the answer can run out mid-thought and leave no answer at all. For a model
    with `reasoning_budget` in the config, the gateway adds that budget to whichever cap the client sent
    (max_tokens or max_completion_tokens). A cap is only a ceiling: answers that finish early cost the
    same, so extra room is paid for only by requests that need it. A request can override the budget with
    the x-reasoning-budget header (kept in payload["_reasoning_budget"]); models without the key ignore it.
    """
    out = {k: v for k, v in payload.items() if k != "_reasoning_budget"}
    if model.reasoning_budget is None:
        return out, 0
    override = payload.get("_reasoning_budget")
    budget = model.reasoning_budget if override is None else int(override)
    if budget <= 0:
        return out, 0
    added = False
    for key in ("max_tokens", "max_completion_tokens"):
        if isinstance(out.get(key), int) and not isinstance(out.get(key), bool):
            out[key] += budget
            added = True
    return out, (budget if added else 0)


def _finish_reason(body: dict) -> str | None:
    try:
        return body["choices"][0].get("finish_reason")
    except (KeyError, IndexError, TypeError, AttributeError):
        return None


class Router:
    def __init__(self, settings: Settings, client: ProviderClient, state=None, sleep=asyncio.sleep,
                 clock=time.monotonic):
        """state: where breakers, quotas and the cache live (gateway/state.py). Default: this process."""
        self.s = settings
        self.client = client
        self.sleep = sleep
        self.clock = clock
        d = settings.reliability.get("deadline_s")
        self.deadline_s = float(d) if d not in (None, "") and float(d) > 0 else None
        state = state or LocalState()
        cache_cfg = settings.cache
        self.stale_s = float(cache_cfg.get("stale_if_error_s") or 0)
        self.cache = (state.cache(cache_cfg.get("ttl_s", 3600), cache_cfg.get("max_entries", 5000), self.stale_s)
                      if cache_cfg.get("enabled") else None)
        b = settings.reliability.get("breaker", {})
        self.breakers = {
            name: state.breaker(name, b.get("failure_threshold", 5), b.get("reset_after_s", 30))
            for name in settings.providers
        }
        self.quotas = {
            name: state.quota(name, p.limits.get("rpm"), p.limits.get("rpd"), p.limits.get("tpm"), p.limits.get("tpd"))
            for name, p in settings.providers.items()
        }
        self.slots = {
            name: ConcurrencyLimit(p.concurrency) for name, p in settings.providers.items() if p.concurrency
        }
        self._latency: dict[str, deque] = {}  # recent call latencies (ms) of models with automatic hedging
        self._hedge_ms: dict[str, tuple[int, float | None]] = {}  # model -> (samples seen, cached delay)
        self._seen: dict[str, int] = {}
        self._inflight: dict[str, asyncio.Future] = {}  # coalescing key -> the leader's result (or None)
        rb = settings.reliability.get("retry_budget")
        ratio = float(rb) if rb not in (None, "") else None
        self.retry_budgets = {name: RetryBudget(ratio) for name in settings.providers} if ratio is not None else {}
        self.retries = int(settings.reliability.get("retries", 2))
        self.backoff = float(settings.reliability.get("backoff_base_s", 0.25))

    # ---------- policy selection ----------

    def default_policy(self) -> str:
        return self.s.routing.get("default_policy") or "rules"

    def pick_by_rules(self, prompt_tokens: int, task: str | None) -> str:
        for rule in self.s.routing.get("rules", []):
            cond = rule.get("when") or {}
            if "task" in cond and cond["task"] != task:
                continue
            if "max_prompt_tokens" in cond and prompt_tokens > cond["max_prompt_tokens"]:
                continue
            event("routing.rule_matched", rule=self.s.routing.get("rules", []).index(rule), model=rule["model"])
            return rule["model"]
        raise NoRouteError("no routing rule matched", [])

    # ---------- public entry ----------

    async def route(
        self, payload: dict[str, Any], policy: str | None = None, task: str | None = None, use_cache: bool = True,
        stream: bool = False, reasoning_budget: int | None = None, deadline_s: float | None = None,
        max_cost_usd: float | None = None, priority: str | None = None,
    ) -> RouteResult:
        """Route a request.

        With stream=True the result carries an open upstream stream, except for the cascade: it has to read a
        whole answer to judge it, so it runs unstreamed (result.stream is None).
        deadline_s: seconds the whole request may take (default: reliability.deadline_s).
        max_cost_usd: skip any model whose worst-case shadow cost for this request is above it.
        priority "low": may use only (1 - reserve) of each provider's limits.
        """
        with tracer.start_as_current_span("route", record_exception=False) as span:
            set_attrs(span, **{"gateway.requested_model": payload.get("model") or "auto", "gateway.task": task})
            try:
                res = await self._route(payload, policy, task, use_cache, stream, reasoning_budget, deadline_s,
                                        max_cost_usd, priority)
            except NoRouteError as e:
                fail(span, str(e))
                set_attrs(span, **{"gateway.errors": e.errors[:20]})
                raise
            set_attrs(span, **{
                "gateway.policy": res.policy, "gateway.served_model": res.served_model,
                "gateway.provider": res.provider, "gateway.attempts": res.attempts, "gateway.cache_hit": res.cache_hit,
                "gateway.stream": res.stream is not None,
            })
            if res.stream is None:  # a stream's usage and cost are only known when it ends
                set_attrs(span, **{
                    "gateway.shadow_cost_usd": res.shadow_cost_usd, "gen_ai.usage.input_tokens": res.prompt_tokens,
                    "gen_ai.usage.output_tokens": res.completion_tokens,
                })
            return res

    async def _route(
        self, payload: dict[str, Any], policy: str | None, task: str | None, use_cache: bool, stream: bool,
        reasoning_budget: int | None = None, deadline_s: float | None = None, max_cost_usd: float | None = None,
        priority: str | None = None,
    ) -> RouteResult:
        started = time.perf_counter()
        requested = payload.get("model") or "auto"
        messages = payload["messages"]
        est_tokens = estimate_tokens(prompt_text(messages))
        task = task or (payload.get("metadata") or {}).get("task")
        payload = {**payload, "_use_cache": use_cache, "_stream": stream}
        if reasoning_budget is not None:
            payload["_reasoning_budget"] = reasoning_budget
        if max_cost_usd is not None:
            payload["_max_cost"] = max_cost_usd
        if priority == "low":
            payload["_priority"] = "low"
        if deadline_s := deadline_s or self.deadline_s:
            payload["_deadline"] = self.clock() + deadline_s
            event("request.deadline", seconds=deadline_s)

        if requested != "auto":
            if requested not in self.s.models:
                raise UnknownModelError(requested)
            policy = "direct"
            result = await self.call_with_fallback(requested, payload, est_tokens)
        else:
            policy = policy or self.default_policy()
            event("routing.policy", policy=policy)
            if policy == "fixed":
                result = await self.call_with_fallback(self.s.routing["fixed"]["model"], payload, est_tokens)
            elif policy == "rules":
                result = await self.call_with_fallback(self.pick_by_rules(est_tokens, task), payload, est_tokens)
            elif policy == "cascade":
                result = await self.run_cascade({**payload, "_stream": False}, est_tokens)
            else:
                raise ValueError(f"unknown policy {policy!r}; use one of {POLICIES}")

        result.policy = policy
        result.requested_model = requested
        result.latency_ms = (time.perf_counter() - started) * 1000
        return result

    async def run_cascade(self, payload: dict, est_tokens: int) -> RouteResult:
        with tracer.start_as_current_span("cascade", record_exception=False) as span:
            try:
                res = await self._run_cascade(payload, est_tokens)
            except NoRouteError as e:
                fail(span, str(e))
                raise
            set_attrs(span, **{"gateway.served_model": res.served_model, "gateway.shadow_cost_usd": res.shadow_cost_usd})
            return res

    async def _run_cascade(self, payload: dict, est_tokens: int) -> RouteResult:
        cfg = self.s.routing.get("cascade", {})
        steps: list[str] = cfg.get("steps", [])
        threshold = float(cfg.get("min_confidence", 0.7))
        # A reasoning model that thinks for long is usually on a hard example. With this set, an answer that
        # took more output tokens than this counts as unsure, whatever confidence it claims. Off when unset.
        long_answer = cfg.get("escalate_above_tokens")
        long_answer = int(long_answer) if long_answer not in (None, "") else None
        # When a step's model is unavailable (quota, 429, breaker) its fallback chain may serve a weaker model,
        # e.g. fast -> local-small. That answer still claims high confidence, so by default the cascade treats
        # it as unsure and moves on: a weaker model must not stand in for the step the cascade is judging.
        trust_weaker = str(cfg.get("trust_weaker_fallback", "false")).strip().lower() in ("1", "true", "yes")
        total_cost, total_attempts, trace = 0.0, 0, []
        last: RouteResult | None = None
        served: set[str] = set()
        for i, model in enumerate(steps):
            if model in served:
                continue  # an earlier step already fell back to this model; don't pay for it twice
            step_payload = payload
            if payload.get("_max_cost") is not None:  # the cap is for the whole cascade, not each step
                step_payload = {**payload, "_max_cost": payload["_max_cost"] - total_cost}
            try:
                res = await self.call_with_fallback(model, step_payload, est_tokens)
            except NoRouteError as e:
                trace.extend(e.errors)
                continue
            total_cost += res.shadow_cost_usd
            total_attempts += res.attempts
            trace.extend(res.trace)
            last = res
            served.add(res.served_model)
            conf = answer_confidence(res.body)
            served_cfg, step_cfg = self.s.models.get(res.served_model), self.s.models.get(model)
            if _finish_reason(res.body) == "length":
                trace.append(f"truncated:{res.served_model}")
            elif (not trust_weaker and served_cfg and step_cfg and served_cfg.tier < step_cfg.tier
                  and i < len(steps) - 1):
                trace.append(f"weaker_fallback:{res.served_model}<{model}")
                event("cascade.weaker_fallback", model=res.served_model, step=model)
                conf = 0.0
            elif long_answer and res.completion_tokens > long_answer and i < len(steps) - 1:
                trace.append(f"long_answer:{res.served_model}:{res.completion_tokens}>{long_answer}")
                event("cascade.long_answer", model=res.served_model, completion_tokens=res.completion_tokens,
                      limit=long_answer)
                conf = 0.0
            trace.append(f"cascade:{res.served_model}:confidence={conf:.2f}")
            event("cascade.step", model=res.served_model, confidence=conf, threshold=threshold)
            remaining = [m for m in steps[i + 1 :] if m not in served]
            if conf >= threshold or not remaining:
                break
            metrics.ESCALATIONS.labels(res.served_model, remaining[0]).inc()
            event("cascade.escalate", from_model=res.served_model, to_model=remaining[0], confidence=conf)
        if last is None:
            raise NoRouteError("cascade: every step failed", trace, deadline=self._expired(payload))
        # The cascade pays for every step it ran, not just the last one.
        last.shadow_cost_usd = total_cost
        last.attempts = total_attempts
        last.trace = trace
        return last

    # ---------- fallback, retries, breaker, quota ----------

    def _left(self, payload: dict) -> float | None:
        """Seconds left before the request's deadline; None without one."""
        d = payload.get("_deadline")
        return None if d is None else d - self.clock()

    def _expired(self, payload: dict) -> bool:
        left = self._left(payload)
        return left is not None and left <= 0

    def candidates(self, model: str) -> list[str]:
        seen, out = set(), []
        for m in [model, *self.s.fallbacks.get(model, [])]:
            if m in self.s.models and m not in seen:
                seen.add(m)
                out.append(m)
        return out

    async def call_with_fallback(self, model_name: str, payload: dict, est_tokens: int) -> RouteResult:
        """Serve one logical model, falling back down its chain. Traced as one span per model asked for."""
        with tracer.start_as_current_span(f"model {model_name}", record_exception=False) as span:
            set_attrs(span, **{"gateway.model": model_name})
            try:
                res = await self._coalesced(model_name, payload, est_tokens)
            except NoRouteError as e:
                fail(span, str(e))
                set_attrs(span, **{"gateway.errors": e.errors[:20]})
                raise
            set_attrs(span, **{
                "gateway.served_model": res.served_model, "gateway.provider": res.provider,
                "gateway.attempts": res.attempts, "gateway.cache_hit": res.cache_hit,
                "gateway.fallback": res.served_model != model_name,
                "gateway.skipped_or_failed": [
                    t for t in res.trace if not t.startswith(("served:", "cache:", "reasoning_budget:"))
                ][:20],
                "gateway.reasoning_budget": next(
                    (int(t.rsplit("+", 1)[1]) for t in res.trace if t.startswith("reasoning_budget:")), None
                ),
            })
            return res

    def hedge_delay_ms(self, model: ModelConfig) -> float | None:
        """When to hedge a call to `model`: its fixed after_ms, or with `auto` its recent latency at the hedge
        quantile, once there are enough samples. These samples are kept per process."""
        if not model.hedge_auto:
            return model.hedge_after_ms
        window = self._latency.get(model.name)
        if not window or len(window) < HEDGE_MIN_SAMPLES:
            return None
        seen, cached = self._hedge_ms.get(model.name, (0, None))
        total = self._seen.get(model.name, 0)
        if cached is None or total - seen >= 16:  # recompute every 16 samples, not on every request
            ordered = sorted(window)
            cached = max(HEDGE_MIN_MS, ordered[min(len(ordered) - 1, int(model.hedge_quantile * len(ordered)))])
            self._hedge_ms[model.name] = (total, cached)
        return cached

    def _observe(self, model: ModelConfig, ms: float) -> None:
        if model.hedge_auto:
            self._latency.setdefault(model.name, deque(maxlen=HEDGE_WINDOW)).append(ms)
            self._seen[model.name] = self._seen.get(model.name, 0) + 1

    def _coalesce_key(self, model_name: str, payload: dict) -> str | None:
        """Requests that would get the same cached answer, or None when the answer isn't cacheable."""
        if self.cache is None or not payload.get("_use_cache", True) or payload.get("_stream"):
            return None
        params = {k: v for k, v in payload.items() if k not in ("messages", "model", "metadata", "stream", "_deadline")}
        return ResponseCache.key(f"coalesce:{model_name}", payload["messages"], params)

    async def _coalesced(self, model_name: str, payload: dict, est_tokens: int) -> RouteResult:
        """Identical cacheable requests that arrive while one is in flight wait for it instead of each
        calling the provider (a user double-clicking, a client retrying, a page fanned out to many users).
        The cache only helps once the first answer is back; this covers the seconds before that.
        Per process: other workers still make their own call, then share through the cache."""
        key = self._coalesce_key(model_name, payload)
        if key is None:
            return await self._call_hedged(model_name, payload, est_tokens)
        if (leader := self._inflight.get(key)) is not None:
            left = self._left(payload)
            try:
                shared = await asyncio.wait_for(asyncio.shield(leader), left)
            except TimeoutError:
                raise NoRouteError(f"deadline exceeded waiting for an identical request to {model_name!r}",
                                   ["coalesced: deadline exceeded"], deadline=True) from None
            if shared is not None:
                metrics.CACHE.labels("coalesced").inc()
                return replace(shared, attempts=0, cache_hit=True, shadow_cost_usd=0.0, cached_tokens=0,
                               trace=[f"coalesced:{shared.served_model}"], stream=None)
            # The leader failed: try for ourselves rather than share its error, which may have been its own
            # (its deadline, its cost cap). Concurrent failures then don't wait on each other.
            return await self._call_hedged(model_name, payload, est_tokens)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._inflight[key] = fut
        res = None
        try:
            res = await self._call_hedged(model_name, payload, est_tokens)
            return res
        finally:
            if self._inflight.get(key) is fut:
                del self._inflight[key]
            fut.set_result(res)

    async def _call_hedged(self, model_name: str, payload: dict, est_tokens: int) -> RouteResult:
        """The model's fallback chain; with hedging on, raced against a second call once the first is slow.

        The hedge is one call to hedge_to with no fallback of its own (the first call still has its whole
        chain). Whichever answers first wins and the other is cancelled. A cancelled call was already counted
        against its provider's quota, and its prompt tokens against the shadow cost, as a provider would bill
        them. Streams aren't hedged: once a stream's first byte has gone to the client there is no switching.
        """
        model = self.s.models.get(model_name)
        if model is None or payload.get("_stream") or not (model.hedge_after_ms or model.hedge_auto):
            return await self._call_with_fallback(model_name, payload, est_tokens)
        hedge_ms = self.hedge_delay_ms(model)
        started = time.perf_counter()

        def observe(res: RouteResult | None) -> None:
            # Only the first call's own model counts; a fallback's or cache hit's latency says nothing
            # about it. A first call cancelled because the hedge won is recorded at the time it was
            # cancelled: a lower bound, but dropping it would hide exactly the slow calls.
            if res is None or (res.served_model == model_name and not res.cache_hit):
                self._observe(model, (time.perf_counter() - started) * 1000)

        if hedge_ms is None:  # auto, still learning this model's latency
            res = await self._call_with_fallback(model_name, payload, est_tokens)
            observe(res)
            return res
        hedge_name = model.hedge_to or model_name
        second: asyncio.Future | None = None
        first = asyncio.ensure_future(self._call_with_fallback(model_name, payload, est_tokens))
        try:
            done, _ = await asyncio.wait({first}, timeout=hedge_ms / 1000)
            if done:
                observe(first.result())
                return first.result()
            event("hedge.start", model=model_name, hedge_model=hedge_name, after_ms=hedge_ms)
            second = asyncio.ensure_future(
                self._call_with_fallback(hedge_name, payload, est_tokens, chain=[hedge_name], hedge=True))
            pending, errors = {first, second}, []
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    try:
                        res = task.result()
                    except NoRouteError as e:
                        errors.extend(e.errors)
                        continue
                    loser = second if task is first else first
                    winner = "first" if task is first else "hedge"
                    metrics.HEDGES.labels(model_name, hedge_name, winner).inc()
                    event("hedge.won", winner=winner, served_model=res.served_model)
                    if task is first:
                        observe(res)
                    elif not first.done():
                        observe(None)
                    if pending:
                        loser.cancel()
                        loser_model = self.s.models[hedge_name if task is first else model_name]
                        res.shadow_cost_usd += shadow_cost(loser_model, est_tokens, 0)
                        res.attempts += 1
                    res.trace = [*errors, *res.trace, f"hedge:{model_name}->{hedge_name}:{winner}_won"]
                    return res
            metrics.HEDGES.labels(model_name, hedge_name, "none").inc()
            raise NoRouteError(f"no model could serve {model_name!r}, hedged with {hedge_name!r}", errors)
        finally:
            for task in (first, second):
                if task is not None and not task.done():
                    task.cancel()

    async def _call_with_fallback(
        self, model_name: str, payload: dict, est_tokens: int, chain: list[str] | None = None, hedge: bool = False,
    ) -> RouteResult:
        errors: list[str] = []
        attempts = 0
        stream = payload.get("_stream", False)
        stale_keys: list[tuple[str, str]] = []  # (model, cache key) tried, for stale-if-error
        for name in chain or self.candidates(model_name):
            if self._expired(payload):
                errors.append(f"{name}: deadline exceeded, not tried")
                if (res := await self._stale(stale_keys, errors, attempts)) is not None:
                    return res
                raise NoRouteError(f"deadline exceeded serving {model_name!r}", errors, deadline=True)
            model = self.s.models[name]
            provider = self.s.providers[model.provider]
            if not provider.configured:
                errors.append(f"{name}: {provider.name} is not configured (no API key or base URL)")
                continue

            call_payload, budget = apply_reasoning_budget(model, payload)

            # Cache is per served model, so a fallback never returns another model's cached answer.
            cache_key = None
            if self.cache is not None and payload.get("_use_cache", True) and not stream:
                params = {k: v for k, v in call_payload.items()
                          if k not in ("messages", "model", "metadata", "stream") and not k.startswith("_")}
                cache_key = self.cache.key(name, payload["messages"], params)
                if (hit := await self.cache.get(cache_key)) is not None:
                    metrics.CACHE.labels("hit").inc()
                    return RouteResult(
                        body=hit.body, policy="", requested_model="", served_model=name, provider=provider.name,
                        attempts=0, cache_hit=True, prompt_tokens=hit.prompt_tokens,
                        completion_tokens=hit.completion_tokens, shadow_cost_usd=0.0, trace=[f"cache:{name}"],
                    )
                if cache_key:
                    metrics.CACHE.labels("miss").inc()
                    stale_keys.append((name, cache_key))

            if model.context is not None:
                need = est_tokens + (call_payload.get("max_tokens") or call_payload.get("max_completion_tokens") or 256)
                if need > model.context:
                    metrics.CONTEXT_SKIPS.labels(name).inc()
                    errors.append(f"{name}: prompt (~{est_tokens} tokens) + output doesn't fit its {model.context}-token context window")
                    continue

            if (cap := payload.get("_max_cost")) is not None:
                out_cap = call_payload.get("max_tokens") or call_payload.get("max_completion_tokens") or ASSUMED_MAX_TOKENS
                worst = shadow_cost(model, est_tokens, out_cap)
                if worst > cap:
                    metrics.COST_CAP_SKIPS.labels(name).inc()
                    errors.append(f"{name}: worst case ${worst:.6f} is over the ${cap:.6f} cost cap")
                    continue

            breaker = self.breakers[provider.name]
            quota = self.quotas[provider.name]
            if not await breaker.allow():
                errors.append(f"{name}: {provider.name} circuit open")
                continue
            slots, lease = self.slots.get(provider.name), None
            if slots is not None:
                left = self._left(payload)
                wait = provider.queue_ms / 1000 if left is None else min(provider.queue_ms / 1000, left)
                if (lease := await slots.acquire(wait)) is None:
                    metrics.PROVIDER_BUSY.labels(provider.name).inc()
                    errors.append(f"{name}: {provider.name} busy ({slots.limit} calls open)")
                    await breaker.release()
                    continue

            # Every attempt counts against the provider's quota when it is sent, with a worst-case token
            # estimate that is corrected once the real usage is known.
            reserve = est_tokens + (call_payload.get("max_tokens") or call_payload.get("max_completion_tokens") or 256)
            handed_off = False  # a stream keeps its slot until it ends
            try:
                for attempt in range(self.retries + 1):
                    left = self._left(payload)
                    if left is not None and left <= 0:
                        await breaker.release()
                        break  # the outer loop reports the deadline
                    timeout = provider.timeout_s if left is None else min(provider.timeout_s, left)
                    share = 1.0 - provider.reserve if payload.get("_priority") == "low" else 1.0
                    if not await quota.acquire(reserve, share):
                        metrics.QUOTA_SKIPS.labels(provider.name).inc()
                        errors.append(f"{name}: {provider.name} near quota")
                        await breaker.release()  # free a half-open probe slot we won't use
                        break
                    attempts += 1
                    if attempt == 0 and (rb := self.retry_budgets.get(provider.name)) is not None:
                        rb.on_first_attempt()
                    t0 = time.perf_counter()
                    try:
                        if stream:
                            upstream = await self._attempt(provider, model, call_payload, attempt, stream=True,
                                                           timeout=timeout)
                        else:
                            result = await self._attempt(provider, model, call_payload, attempt, hedge=hedge,
                                                         timeout=timeout)
                    except asyncio.CancelledError:
                        # The other half of a hedge won. This call says nothing about the provider's health.
                        await asyncio.shield(breaker.release())
                        raise
                    except ProviderError as e:
                        metrics.UPSTREAM_LATENCY.labels(provider.name).observe(time.perf_counter() - t0)
                        kind = "rate_limited" if e.status == 429 else ((e.kind or "network") if e.status is None else f"http_{e.status}")
                        metrics.UPSTREAM_ERRORS.labels(provider.name, kind).inc()
                        errors.append(f"{name} attempt {attempt + 1}: {e}")
                        if e.status == 429:
                            # Don't hammer a rate-limited provider; cool it down and move to the next model.
                            await quota.cooldown(e.retry_after or 30)
                            event("provider.cooldown", provider=provider.name, seconds=e.retry_after or 30)
                            await breaker.release()
                            break
                        if not e.provider_fault:
                            # The request itself was rejected; another provider may accept it, but this
                            # one isn't broken, so the breaker doesn't count it and we don't retry it here.
                            await breaker.release()
                            break
                        if e.is_timeout and timeout < provider.timeout_s:
                            # Cut short by the request's deadline, not the provider's own timeout: that says
                            # little about the provider's health, so the breaker doesn't count it.
                            await breaker.release()
                            break
                        if e.is_timeout:
                            # A slow provider is likely to be slow again: count it against the breaker and
                            # move to the next model instead of making the client wait another full timeout.
                            state = await breaker.record_failure()
                            metrics.BREAKER_OPEN.labels(provider.name).set(1 if state is State.OPEN else 0)
                            break
                        state = await breaker.record_failure()
                        metrics.BREAKER_OPEN.labels(provider.name).set(1 if state is State.OPEN else 0)
                        if not e.retryable or state is not State.CLOSED or attempt == self.retries:
                            break  # out of retries: go straight to the next model, don't wait a backoff first
                        if (rb := self.retry_budgets.get(provider.name)) is not None and not rb.try_spend():
                            metrics.RETRY_BUDGET_EXHAUSTED.labels(provider.name).inc()
                            errors.append(f"{name}: retry budget spent, not retried")
                            break
                        wait = self.backoff * (2**attempt)
                        if (left := self._left(payload)) is not None and wait >= left:
                            break  # no time to wait and retry here; the next model may still answer in time
                        event("retry.backoff", provider=provider.name, attempt=attempt + 1, wait_s=wait)
                        await self.sleep(wait)
                        continue

                    await breaker.record_success()
                    metrics.BREAKER_OPEN.labels(provider.name).set(0)
                    notes = [*errors, f"reasoning_budget:{name}=+{budget}"] if budget else errors
                    if name != model_name:
                        metrics.FALLBACKS.labels(model_name, name).inc()
                    if stream:
                        # Token counts arrive at the end of the stream; the caller corrects the reservation then.
                        handed_off = True
                        return RouteResult(
                            body={}, policy="", requested_model="", served_model=name, provider=provider.name,
                            attempts=attempts, cache_hit=False, prompt_tokens=0, completion_tokens=0,
                            shadow_cost_usd=0.0, trace=[*notes, f"served:{name}"], stream=upstream,
                            quota_reserved=reserve,
                            release=None if slots is None else (lambda s=slots, lease=lease: s.release(lease)),
                        )
                    metrics.UPSTREAM_LATENCY.labels(provider.name).observe(time.perf_counter() - t0)
                    await quota.add_tokens(((result.prompt_tokens + result.completion_tokens) or est_tokens) - reserve)
                    if self.cache is not None and cache_key:
                        await self.cache.put(cache_key, result)
                    return self._result(model, provider.name, result, attempts, notes)
            finally:
                if slots is not None and not handed_off:
                    slots.release(lease)  # done with this model (served, failed or cancelled): free its slot

        if (res := await self._stale(stale_keys, errors, attempts)) is not None:
            return res
        if self._expired(payload):
            raise NoRouteError(f"deadline exceeded serving {model_name!r}", errors, deadline=True)
        raise NoRouteError(f"no model could serve {model_name!r}", errors)

    async def _stale(self, keys: list[tuple[str, str]], errors: list[str], attempts: int) -> RouteResult | None:
        """Stale-if-error: nothing could answer, so serve an expired cached answer to the same request, if one
        is still kept (cache.stale_if_error_s). Same model order as the chain, so the best one available wins."""
        if not self.stale_s or self.cache is None:
            return None
        for name, key in keys:
            if (hit := await self.cache.get_stale(key)) is not None:
                metrics.CACHE.labels("stale").inc()
                event("cache.stale_served", model=name)
                return RouteResult(
                    body=hit.body, policy="", requested_model="", served_model=name,
                    provider=self.s.models[name].provider, attempts=attempts, cache_hit=True,
                    prompt_tokens=hit.prompt_tokens, completion_tokens=hit.completion_tokens, shadow_cost_usd=0.0,
                    trace=[*errors, f"stale:{name}"],
                )
        return None

    async def _attempt(
        self, provider, model: ModelConfig, payload: dict, attempt: int, stream: bool = False, hedge: bool = False,
        timeout: float | None = None,
    ):
        """One upstream call, as a CLIENT span named and tagged per the OpenTelemetry GenAI conventions.
        With stream=True it returns the open upstream response; the span then covers connecting up to the
        response headers, and the rest of the stream shows in the server span, which ends at the last byte."""
        attrs = {
            "gen_ai.operation.name": "chat", "gen_ai.provider.name": provider.name,
            "gen_ai.request.model": model.upstream, "gateway.model": model.name, "gateway.attempt": attempt + 1,
            "gateway.stream": stream, "gateway.hedge": hedge,
        }
        if (mt := payload.get("max_tokens")) is not None:
            attrs["gen_ai.request.max_tokens"] = mt
        with tracer.start_as_current_span(
            f"chat {model.upstream}", kind=SpanKind.CLIENT, attributes=attrs, record_exception=False
        ) as span:
            try:
                # httpx's timeout limits each phase (connect, each read), so a provider that trickles bytes
                # can outlast it; the deadline needs a hard limit on the whole call.
                call = (self.client.start_stream(provider, model, payload, timeout=timeout) if stream
                        else self.client.chat(provider, model, payload, timeout=timeout))
                try:
                    r = await asyncio.wait_for(call, timeout) if timeout is not None else await call
                except TimeoutError as e:
                    why = " (request deadline)" if timeout < provider.timeout_s else ""
                    raise ProviderError(provider.name, f"timeout after {timeout:g}s{why}", kind="timeout") from e
                if stream:
                    return r
            except asyncio.CancelledError:
                set_attrs(span, **{"gateway.cancelled": True})
                raise
            except ProviderError as e:
                kind = e.kind or (f"http_{e.status}" if e.status else "error")
                set_attrs(span, **{"error.type": kind, "http.response.status_code": e.status})
                fail(span, str(e))
                raise
            if span.is_recording():
                choices = r.body.get("choices") or []
                set_attrs(span, **{
                    "gen_ai.usage.input_tokens": r.prompt_tokens, "gen_ai.usage.output_tokens": r.completion_tokens,
                    "gen_ai.response.finish_reasons": [str(c.get("finish_reason")) for c in choices],
                })
            return r

    @staticmethod
    def _result(model: ModelConfig, provider: str, r: UpstreamResult, attempts: int, trace: list[str]) -> RouteResult:
        return RouteResult(
            body=r.body, policy="", requested_model="", served_model=model.name, provider=provider,
            attempts=attempts, cache_hit=False, prompt_tokens=r.prompt_tokens,
            completion_tokens=r.completion_tokens,
            shadow_cost_usd=shadow_cost(model, r.prompt_tokens, r.completion_tokens, r.cached_tokens),
            cached_tokens=r.cached_tokens,
            trace=[*trace, f"served:{model.name}"],
        )
