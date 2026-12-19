"""Load config/providers.yaml, expanding ${VAR:-default} from the environment."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_PLACEHOLDERS = ("your-", "your_", "<", "changeme", "xxx", "sk-...", "todo")
_ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")


def _expand(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV_PATTERN.sub(lambda m: os.environ.get(m.group(1), m.group(2) or ""), value)
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v) for v in value]
    return value


@dataclass
class ProviderConfig:
    name: str
    base_url: str
    api_key_env: str | None
    timeout_s: float = 30
    limits: dict[str, int] = field(default_factory=dict)
    # Share of every limit kept back from low-priority requests (x-priority: low, e.g. eval or batch jobs),
    # so interactive traffic still has quota when a batch has used its part. 0 = no reserve.
    reserve: float = 0.0
    # Calls open at once to this provider, per process (None = no limit), and how long a request waits
    # for a free slot before going to the next model in its chain. For a local model that serves one or
    # two requests at a time and queues the rest.
    concurrency: int | None = None
    queue_ms: float = 0.0

    @property
    def api_key(self) -> str | None:
        """The key, or None if it is missing, blank, a comment, or an obvious placeholder."""
        if not self.api_key_env:
            return None
        value = (os.environ.get(self.api_key_env) or "").strip().strip("'\"")
        if not value or value.startswith("#") or value.lower().startswith(_PLACEHOLDERS):
            return None
        return value

    @property
    def configured(self) -> bool:
        """A provider with no base URL, or that needs a key but has none, is skipped by the router.
        Setting e.g. OLLAMA_BASE_URL= (empty) turns the local model off on a box too small to run it."""
        if not self.base_url:
            return False
        return self.api_key_env is None or bool(self.api_key)


@dataclass
class ModelConfig:
    name: str
    provider: str
    upstream: str
    tier: int
    price_input: float  # USD per 1M tokens
    price_output: float
    price_cached_input: float | None = None  # USD per 1M prompt tokens served from the provider's prompt cache
    # Tokens the model can take in and write out together. A request whose prompt plus max_tokens can't fit
    # skips the model (Ollama would cut the prompt off silently; hosted APIs answer 400). None = unknown.
    context: int | None = None
    params: dict[str, Any] = field(default_factory=dict)  # defaults sent upstream, e.g. reasoning_effort
    # Reasoning models spend hidden "thinking" tokens out of max_tokens before they write the answer. The
    # gateway adds this many tokens to a client's max_tokens for this model, so the client's cap stays a cap
    # on the answer. None means "not a reasoning model": the x-reasoning-budget header doesn't apply.
    reasoning_budget: int | None = None
    # Hedging: if this model hasn't answered after hedge_after_ms, send the same request to hedge_to (default:
    # this model again) and take whichever answers first. Cuts tail latency for extra upstream calls. None = off.
    hedge_after_ms: float | None = None
    hedge_to: str | None = None
    # after_ms: auto -> hedge after the model's own recent latency at this quantile (measured by the gateway),
    # so the share of hedged requests stays about 1 - quantile as the provider speeds up or slows down.
    hedge_auto: bool = False
    hedge_quantile: float = 0.95


@dataclass
class Settings:
    providers: dict[str, ProviderConfig]
    models: dict[str, ModelConfig]
    fallbacks: dict[str, list[str]]
    routing: dict[str, Any]
    reliability: dict[str, Any]
    cache: dict[str, Any]
    db_path: str = "data/requests.db"
    log_retention_days: float = 0  # delete request-log rows older than this; 0 = keep everything


def _opt_int(value: Any) -> int | None:
    """An int from YAML or an expanded ${VAR:-default} string; None when the key is absent."""
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return 0
    n = int(value)
    if n < 0:
        raise ValueError(f"reasoning_budget must be >= 0, got {n}")
    return n


def _opt_ms(value: Any) -> float | None:
    """A delay in ms from YAML or ${VAR:-}; None (off) when absent, empty or 0."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    ms = float(value)
    if ms < 0:
        raise ValueError(f"hedge after_ms must be >= 0, got {ms}")
    return ms or None


def _is_auto(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower() == "auto"


def load_settings(path: str | Path | None = None) -> Settings:
    path = Path(path or os.environ.get("GATEWAY_CONFIG", "config/providers.yaml"))
    raw = _expand(yaml.safe_load(path.read_text()))

    providers = {
        name: ProviderConfig(
            name=name,
            base_url=p["base_url"].rstrip("/"),
            api_key_env=p.get("api_key_env"),
            timeout_s=float(p.get("timeout_s", 30)),
            limits={k: int(v) for k, v in (p.get("limits") or {}).items()
                    if k not in ("reserve", "concurrency", "queue_ms") and v not in (None, "")},
            reserve=float((p.get("limits") or {}).get("reserve", 0) or 0),
            concurrency=int(c) if (c := (p.get("limits") or {}).get("concurrency")) not in (None, "") else None,
            queue_ms=float((p.get("limits") or {}).get("queue_ms") or 0),
        )
        for name, p in raw["providers"].items()
    }
    models = {
        name: ModelConfig(
            name=name,
            provider=m["provider"],
            upstream=m["upstream"],
            tier=int(m.get("tier", 0)),
            price_input=float(m.get("price", {}).get("input", 0)),
            price_output=float(m.get("price", {}).get("output", 0)),
            context=_opt_int(m.get("context")) or None,  # empty or 0 = unknown
            price_cached_input=(float(m["price"]["cached_input"])
                                if (m.get("price") or {}).get("cached_input") is not None else None),
            params=m.get("params") or {},
            reasoning_budget=_opt_int(m.get("reasoning_budget")),
            hedge_auto=_is_auto((m.get("hedge") or {}).get("after_ms")),
            hedge_after_ms=None if _is_auto((m.get("hedge") or {}).get("after_ms"))
            else _opt_ms((m.get("hedge") or {}).get("after_ms")),
            hedge_to=(m.get("hedge") or {}).get("to") or None,
            hedge_quantile=float((m.get("hedge") or {}).get("quantile", 0.95)),
        )
        for name, m in raw["models"].items()
    }
    for p in providers.values():
        if p.concurrency is not None and p.concurrency < 1:
            raise ValueError(f"provider {p.name!r}: limits.concurrency must be at least 1, got {p.concurrency}")
        if p.queue_ms < 0:
            raise ValueError(f"provider {p.name!r}: limits.queue_ms can't be negative, got {p.queue_ms}")
        if not 0 <= p.reserve < 1:
            raise ValueError(f"provider {p.name!r}: limits.reserve must be from 0 to below 1, got {p.reserve}")
    for m in models.values():
        if m.provider not in providers:
            raise ValueError(f"model {m.name!r} uses unknown provider {m.provider!r}")
        if not 0.5 <= m.hedge_quantile < 1:
            raise ValueError(f"model {m.name!r}: hedge quantile must be from 0.5 to below 1")
        if m.hedge_to and m.hedge_to not in models:
            raise ValueError(f"model {m.name!r} hedges to unknown model {m.hedge_to!r}")

    return Settings(
        providers=providers,
        models=models,
        fallbacks=raw.get("fallbacks", {}),
        routing=raw.get("routing", {}),
        reliability=raw.get("reliability", {}),
        cache=raw.get("cache", {}),
        db_path=os.environ.get("GATEWAY_DB", "data/requests.db"),
        log_retention_days=float(os.environ.get("GATEWAY_LOG_RETENTION_DAYS") or 0),
    )
