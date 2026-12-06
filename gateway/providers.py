"""One async client for every OpenAI-compatible upstream."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from .config import ModelConfig, ProviderConfig


class ProviderError(Exception):
    def __init__(
        self, provider: str, message: str, status: int | None = None, retry_after: float | None = None, kind: str = ""
    ):
        super().__init__(f"{provider}: {message}")
        self.kind = kind
        self.provider = provider
        self.status = status
        self.retry_after = retry_after

    @property
    def is_timeout(self) -> bool:
        return self.kind == "timeout"

    @property
    def retryable(self) -> bool:
        # Network errors, timeouts, 429 and 5xx are worth another try (possibly elsewhere); 4xx are not.
        return self.status is None or self.status == 429 or self.status >= 500


@dataclass
class UpstreamResult:
    body: dict[str, Any]
    prompt_tokens: int
    completion_tokens: int


class ProviderClient:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def chat(self, provider: ProviderConfig, model: ModelConfig, payload: dict[str, Any]) -> UpstreamResult:
        headers = {"Content-Type": "application/json"}
        if provider.api_key:
            headers["Authorization"] = f"Bearer {provider.api_key}"
        # Model defaults (e.g. reasoning_effort) apply only where the client didn't set the field itself.
        body = {**model.params, **payload, "model": model.upstream, "stream": False}
        body.pop("metadata", None)  # gateway-only fields; some providers reject unknown keys
        body.pop("_use_cache", None)

        try:
            resp = await self.client.post(
                f"{provider.base_url}/chat/completions", json=body, headers=headers, timeout=provider.timeout_s
            )
        except httpx.TimeoutException as e:
            msg = f"timeout after {provider.timeout_s:g}s ({type(e).__name__})"
            raise ProviderError(provider.name, msg, kind="timeout") from e
        except httpx.HTTPError as e:
            raise ProviderError(provider.name, f"network: {type(e).__name__} {e}", kind="network") from e

        if resp.status_code >= 400:
            retry_after = None
            if ra := resp.headers.get("retry-after"):
                try:
                    retry_after = float(ra)
                except ValueError:
                    pass
            raise ProviderError(provider.name, resp.text[:300], status=resp.status_code, retry_after=retry_after)

        data = resp.json()
        usage = data.get("usage") or {}
        prompt = int(usage.get("prompt_tokens") or 0)
        completion = int(usage.get("completion_tokens") or 0)
        total = int(usage.get("total_tokens") or 0)
        # Thinking models (e.g. Gemini) bill hidden reasoning tokens as output but may leave them out of
        # completion_tokens; they only show up in total_tokens. Count them so shadow cost is honest.
        if total > prompt + completion:
            completion = total - prompt
        return UpstreamResult(body=data, prompt_tokens=prompt, completion_tokens=completion)
