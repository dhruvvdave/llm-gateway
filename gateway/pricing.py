"""Shadow cost: what a request would have cost at the provider's public paid price."""

from __future__ import annotations

from .config import ModelConfig


def shadow_cost(model: ModelConfig, prompt_tokens: int, completion_tokens: int) -> float:
    return (prompt_tokens * model.price_input + completion_tokens * model.price_output) / 1_000_000


def estimate_tokens(text: str) -> int:
    """Cheap token estimate (~4 chars/token) for routing and quota checks before we have real usage."""
    return max(1, len(text) // 4)
