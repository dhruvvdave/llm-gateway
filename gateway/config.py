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
    params: dict[str, Any] = field(default_factory=dict)  # defaults sent upstream, e.g. reasoning_effort


@dataclass
class Settings:
    providers: dict[str, ProviderConfig]
    models: dict[str, ModelConfig]
    fallbacks: dict[str, list[str]]
    routing: dict[str, Any]
    reliability: dict[str, Any]
    cache: dict[str, Any]
    db_path: str = "data/requests.db"


def load_settings(path: str | Path | None = None) -> Settings:
    path = Path(path or os.environ.get("GATEWAY_CONFIG", "config/providers.yaml"))
    raw = _expand(yaml.safe_load(path.read_text()))

    providers = {
        name: ProviderConfig(
            name=name,
            base_url=p["base_url"].rstrip("/"),
            api_key_env=p.get("api_key_env"),
            timeout_s=float(p.get("timeout_s", 30)),
            limits=p.get("limits") or {},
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
            params=m.get("params") or {},
        )
        for name, m in raw["models"].items()
    }
    for m in models.values():
        if m.provider not in providers:
            raise ValueError(f"model {m.name!r} uses unknown provider {m.provider!r}")

    return Settings(
        providers=providers,
        models=models,
        fallbacks=raw.get("fallbacks", {}),
        routing=raw.get("routing", {}),
        reliability=raw.get("reliability", {}),
        cache=raw.get("cache", {}),
        db_path=os.environ.get("GATEWAY_DB", "data/requests.db"),
    )
