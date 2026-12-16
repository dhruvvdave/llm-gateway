"""OpenAI-compatible request/response shapes (the subset the gateway needs)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")
    role: Literal["system", "developer", "user", "assistant", "tool"]
    content: str | list[Any] | None = None


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")  # pass unknown OpenAI params through
    model: str = "auto"
    messages: list[ChatMessage]
    temperature: float | None = None
    max_tokens: int | None = None
    stream: bool = False
    metadata: dict[str, Any] | None = Field(default=None, description="Routing hints, e.g. {'task': 'classify'}")


class Usage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class GatewayInfo(BaseModel):
    """Extra block added to every response so clients can see what the gateway did."""

    policy: str
    requested_model: str
    served_model: str
    provider: str
    attempts: int
    cache_hit: bool
    latency_ms: float
    shadow_cost_usd: float
