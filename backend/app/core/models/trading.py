"""Trigger -> verdict -> risk -> order contracts (PRD sections 4, 5, 8)."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.core.enums import (
    CalibrationStatus,
    Environment,
    OrderState,
    OutcomeResult,
    Provenance,
    RiskAction,
    Side,
    TriggerMode,
    TriggerSource,
    Venue,
)
from app.core.models.base import FrozenModel, Money, NonNegDecimal, PosDecimal, UtcDatetime


class TriggerEvent(FrozenModel):
    """FR-M2-03. Dedupe key: (strategy, instrument, direction, bar_time)."""

    id: UUID
    tenant_id: UUID
    strategy_id: UUID
    instrument: str
    timeframe: str
    direction: Side | None = None
    source: TriggerSource
    mode: TriggerMode = TriggerMode.AI_FILTER
    bar_time: UtcDatetime | None = None
    raw: dict[str, Any] = Field(default_factory=dict)
    received_at: UtcDatetime

    def dedupe_key(self) -> tuple[UUID, str, str | None, str | None]:
        return (
            self.strategy_id,
            self.instrument,
            self.direction.value if self.direction else None,
            self.bar_time.isoformat() if self.bar_time else None,
        )


class Claim(FrozenModel):
    text: str
    provenance: Provenance


class AdvisoryLevels(FrozenModel):
    """LLM-suggested levels. ADVISORY ONLY (FR-M3-07): never copied into an OrderIntent."""

    entry: Money | None = None
    stop: Money | None = None
    target: Money | None = None


class AgentReport(FrozenModel):
    agent: str
    headline: str
    claims: tuple[Claim, ...] = ()
    advisory_levels: AdvisoryLevels | None = None
    prompt_version: str | None = None
    model_id: str | None = None
    failed: bool = False
    error: str | None = None


class Verdict(FrozenModel):
    """FR-M3-05."""

    take: bool
    direction: Side | None = None
    confidence: int = Field(ge=0, le=100)
    thesis: str
    invalidation: str = ""
    risk_notes: str = ""
    evidence: tuple[str, ...] = ()
    advisory_levels: AdvisoryLevels | None = None
    status: Literal["available", "unavailable"] = "available"
    ai_reviewed: bool = True  # False when the FR-M3-12 rules_only fallback is used

    @model_validator(mode="after")
    def _take_needs_direction(self) -> Verdict:
        if self.take and self.direction is None:
            raise ValueError("take=True requires a direction")
        return self


class RiskReason(FrozenModel):
    rule: str
    outcome: Literal["pass", "reduce", "veto", "note"]
    detail: str


class RiskDecision(FrozenModel):
    """FR-M6 output. All numeric fields come from the deterministic engine."""

    action: RiskAction
    size: NonNegDecimal
    sl: PosDecimal | None = None
    tp: PosDecimal | None = None
    size_factor: NonNegDecimal = Decimal(1)
    reasons: tuple[RiskReason, ...] = ()
    ruleset_version: str
    requires_manual_confirm: bool = True
    calibration_status: CalibrationStatus = CalibrationStatus.NOT_CALIBRATED
    # Computed by the engine so the executor never re-derives them (Module 3):
    entry_price: PosDecimal | None = None
    risk_amount: NonNegDecimal | None = None  # account-currency amount risked at the stop
    risk_pct_used: NonNegDecimal | None = None
    pause_strategy: bool = False  # drawdown cap hit: pause the strategy (FR-M6-04)

    @model_validator(mode="after")
    def _consistent(self) -> RiskDecision:
        if self.action is RiskAction.VETO:
            if self.size != 0:
                raise ValueError("a veto must have size 0")
        elif self.size <= 0 or self.sl is None:
            raise ValueError("approve/reduce requires size > 0 and a stop loss")
        return self


class OrderIntent(FrozenModel):
    """Absolute-quantity order handed to the executor (FR-M7-01).

    ``params_origin`` is structurally fixed to ``risk_engine``: no price/size/stop field can be
    declared as sourced from an LLM (principle 1). Fields are Decimal-only, never free text.
    """

    id: UUID
    tenant_id: UUID
    strategy_id: UUID
    decision_id: UUID
    idempotency_key: str = Field(min_length=8)
    instrument: str
    venue: Venue
    environment: Environment
    side: Side
    qty: PosDecimal
    sl: PosDecimal
    tp: PosDecimal | None = None
    tags: tuple[str, ...] = ()
    params_origin: Literal["risk_engine"] = "risk_engine"


class Order(FrozenModel):
    id: UUID
    tenant_id: UUID
    intent_id: UUID
    venue_order_id: str | None = None
    instrument: str
    side: Side
    qty: PosDecimal
    filled_qty: NonNegDecimal = Decimal(0)
    state: OrderState = OrderState.CREATED
    reject_reason: str | None = None
    client_order_id: str | None = None  # == OrderIntent.idempotency_key as sent to the venue
    avg_fill_price: PosDecimal | None = None
    position_id: str | None = None  # venue position this order opened (when known)
    created_at: UtcDatetime
    updated_at: UtcDatetime

    @model_validator(mode="after")
    def _filled_le_qty(self) -> Order:
        if self.filled_qty > self.qty:
            raise ValueError("filled_qty exceeds qty")
        return self


class Fill(FrozenModel):
    id: UUID
    tenant_id: UUID
    order_id: UUID
    price: PosDecimal
    qty: PosDecimal
    fee: NonNegDecimal = Decimal(0)
    time: UtcDatetime


class Position(FrozenModel):
    id: str
    instrument: str
    venue: Venue
    side: Side
    qty: PosDecimal
    entry_price: PosDecimal
    sl: PosDecimal | None = None
    tp: PosDecimal | None = None
    unrealized_pnl: Money = Decimal(0)
    opened_at: UtcDatetime
    tags: tuple[str, ...] = ()  # FR-M7-06: magic number / orderLinkId / correlation id

    @property
    def system_tagged(self) -> bool:
        return any(t.startswith("hnyzon:") for t in self.tags)


class AccountState(FrozenModel):
    account_ref: str  # masked/opaque reference, never a raw account number
    venue: Venue
    environment: Environment
    currency: str
    equity: Money
    balance: Money
    day_start_balance: Money
    realized_pnl_today: Money = Decimal(0)
    floating_pnl: Money = Decimal(0)
    free_margin: Money | None = None  # None => unknown (margin-checked venues then fail closed)
    as_of: UtcDatetime


class Outcome(FrozenModel):
    decision_id: UUID
    result: OutcomeResult
    r_multiple: Money
    pnl: Money
    mae: Money | None = None
    mfe: Money | None = None
    fees: NonNegDecimal = Decimal(0)
    closed_at: UtcDatetime


class BaselineResult(FrozenModel):
    """FR-M5-04: what the rules-only path would have done."""

    decision_id: UUID
    would_take: bool
    direction: Side | None = None
    size: NonNegDecimal | None = None
    sl: PosDecimal | None = None
    tp: PosDecimal | None = None
    result: OutcomeResult | None = None
    r_multiple: Money | None = None
    pnl: Money | None = None
