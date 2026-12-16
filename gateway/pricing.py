"""Shadow cost: what a request would have cost at the provider's public paid price."""

from __future__ import annotations

from .config import ModelConfig


def shadow_cost(model: ModelConfig, prompt_tokens: int, completion_tokens: int, cached_tokens: int = 0) -> float:
    """cached_tokens: the part of the prompt the provider served from its prompt cache, billed at the model's
    cached-input price (Groq: half price on gpt-oss; Gemini: a tenth). Without a cached price, full price."""
    cached = min(max(cached_tokens, 0), prompt_tokens)
    cached_price = model.price_input if model.price_cached_input is None else model.price_cached_input
    return ((prompt_tokens - cached) * model.price_input + cached * cached_price
            + completion_tokens * model.price_output) / 1_000_000


def estimate_tokens(text: str) -> int:
    """Cheap token estimate (~4 chars/token) for routing and quota checks before we have real usage."""
    return max(1, len(text) // 4)
