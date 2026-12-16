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
    def provider_fault(self) -> bool:
        """Does this error say the provider is unhealthy? A 400/404/422 is usually the request's fault
        (an unsupported parameter, say), so it must not open the breaker for every other client."""
        return self.status is None or self.status in (401, 403) or self.status >= 500

    @property
    def retryable(self) -> bool:
        # Network errors, timeouts, 429 and 5xx are worth another try (possibly elsewhere); 4xx are not.
        return self.status is None or self.status == 429 or self.status >= 500


@dataclass
class UpstreamResult:
    body: dict[str, Any]
    prompt_tokens: int
    completion_tokens: int
    cached_tokens: int = 0  # prompt tokens the provider served from its prompt cache (cheaper)


class ProviderClient:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    @staticmethod
    def _request(provider: ProviderConfig, model: ModelConfig, payload: dict[str, Any], stream: bool):
        headers = {"Content-Type": "application/json"}
        if provider.api_key:
            headers["Authorization"] = f"Bearer {provider.api_key}"
        # Model defaults (e.g. reasoning_effort) apply only where the client didn't set the field itself.
        body = {**model.params, **payload, "model": model.upstream, "stream": stream}
        body.pop("metadata", None)  # gateway-only fields; some providers reject unknown keys
        for key in [k for k in body if k.startswith("_")]:  # _use_cache, _stream, _deadline, ...
            del body[key]
        if stream:
            # Ask for a final usage chunk so streamed requests get real token counts and shadow cost.
            body["stream_options"] = {**(payload.get("stream_options") or {}), "include_usage": True}
        else:
            body.pop("stream_options", None)
        return headers, body

    @staticmethod
    def _error(provider: ProviderConfig, resp: httpx.Response, text: str) -> ProviderError:
        retry_after = None
        if ra := resp.headers.get("retry-after"):
            try:
                retry_after = float(ra)
            except ValueError:
                pass
        return ProviderError(provider.name, text[:300], status=resp.status_code, retry_after=retry_after)

    async def start_stream(
        self, provider: ProviderConfig, model: ModelConfig, payload: dict[str, Any], timeout: float | None = None,
    ) -> httpx.Response:
        """Open a streaming call and check its status. The caller reads the SSE lines and must aclose() it.
        timeout: seconds, at most the provider's own timeout (a request deadline can shorten it)."""
        timeout = provider.timeout_s if timeout is None else timeout
        headers, body = self._request(provider, model, payload, stream=True)
        req = self.client.build_request(
            "POST", f"{provider.base_url}/chat/completions", json=body, headers=headers, timeout=timeout
        )
        try:
            resp = await self.client.send(req, stream=True)
        except httpx.TimeoutException as e:
            raise ProviderError(provider.name, f"timeout after {timeout:g}s ({type(e).__name__})",
                                kind="timeout") from e
        except httpx.HTTPError as e:
            raise ProviderError(provider.name, f"network: {type(e).__name__} {e}", kind="network") from e
        if resp.status_code >= 400:
            text = (await resp.aread()).decode(errors="replace")
            await resp.aclose()
            raise self._error(provider, resp, text)
        return resp

    async def chat(
        self, provider: ProviderConfig, model: ModelConfig, payload: dict[str, Any], timeout: float | None = None,
    ) -> UpstreamResult:
        timeout = provider.timeout_s if timeout is None else timeout
        headers, body = self._request(provider, model, payload, stream=False)

        try:
            resp = await self.client.post(
                f"{provider.base_url}/chat/completions", json=body, headers=headers, timeout=timeout
            )
        except httpx.TimeoutException as e:
            msg = f"timeout after {timeout:g}s ({type(e).__name__})"
            raise ProviderError(provider.name, msg, kind="timeout") from e
        except httpx.HTTPError as e:
            raise ProviderError(provider.name, f"network: {type(e).__name__} {e}", kind="network") from e

        if resp.status_code >= 400:
            raise self._error(provider, resp, resp.text)

        try:
            data = resp.json()
            data["choices"][0]["message"]
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise ProviderError(provider.name, f"malformed response: {resp.text[:200]}", kind="bad_response") from e
        prompt, completion = usage_tokens(data.get("usage"))
        return UpstreamResult(body=data, prompt_tokens=prompt, completion_tokens=completion,
                              cached_tokens=cached_tokens(data.get("usage")))


def cached_tokens(usage: dict | None) -> int:
    """Prompt tokens served from the provider's prompt cache (OpenAI's prompt_tokens_details.cached_tokens,
    which Groq and Gemini's OpenAI-compatible API also report). 0 if the provider doesn't say."""
    details = (usage or {}).get("prompt_tokens_details") or {}
    try:
        return int(details.get("cached_tokens") or 0)
    except (TypeError, ValueError):
        return 0


def usage_tokens(usage: dict | None) -> tuple[int, int]:
    """(prompt, completion) tokens from an OpenAI usage block."""
    usage = usage or {}
    prompt = int(usage.get("prompt_tokens") or 0)
    completion = int(usage.get("completion_tokens") or 0)
    total = int(usage.get("total_tokens") or 0)
    # Thinking models (e.g. Gemini) bill hidden reasoning tokens as output but may leave them out of
    # completion_tokens; they only show up in total_tokens. Count them so shadow cost is honest.
    if total > prompt + completion:
        completion = total - prompt
    return prompt, completion
