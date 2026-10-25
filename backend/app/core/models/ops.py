"""Small contracts used by the interface Protocols (ticks, health, LLM, notifications)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import Field

from app.core.models.base import FrozenModel, Money, NonNegDecimal, PosDecimal, UtcDatetime


class Tick(FrozenModel):
    instrument: str
    bid: PosDecimal
    ask: PosDecimal
    time: UtcDatetime

    @property
    def spread(self) -> NonNegDecimal:
        return self.ask - self.bid


class HealthStatus(FrozenModel):
    ok: bool
    detail: str = ""
    checked_at: UtcDatetime


class CloseResult(FrozenModel):
    """FR-M6-13: kill switch reports closed/failed per position."""

    position_id: str
    closed: bool
    error: str | None = None


LLMTier = Literal["fast", "deep"]


class LLMRequest(FrozenModel):
    tier: LLMTier
    system: str
    prompt: str
    max_tokens: int = Field(default=2048, gt=0)
    json_schema_name: str | None = None
    image_refs: tuple[str, ...] = ()
    prompt_version: str | None = None
    json_schema: dict[str, Any] | None = (
        None  # structured-output mode (provider enforces it where supported)
    )
    agent: str | None = None  # who is asking (accounting / fake-LLM routing)


class LLMResponse(FrozenModel):
    text: str
    model_id: str
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    # FR-M3-08: None means "unpriced" (unknown pricing); never silently zero.
    cost_usd: Money | None = None
    stop_reason: str | None = None
    cached: bool = False  # FR-M9-02: replayed from the response cache, not a fresh model call


class NotificationAction(FrozenModel):
    """A button/link on a notification (e.g. a signed approve or reject link)."""

    label: str
    url: str


class Notification(FrozenModel):
    event_type: str
    title: str
    body: str
    severity: Literal["info", "warning", "critical"] = "info"
    actions: tuple[NotificationAction, ...] = ()
