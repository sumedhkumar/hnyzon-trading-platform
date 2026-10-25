"""Everything the risk engine reads, as one JSON-serialisable model (so ``python -m app.risk.explain`` works).

The engine imports nothing outside ``app.core``/``app.risk``: data-health and calendar logic live in
``app.data`` and are passed in as plain ``DataQuality`` / ``EventRisk`` values by the caller. Optional
fields are ``None`` when the caller could not obtain them: the engine then FAILS CLOSED and names the input.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import Field

from app.core.enums import CalibrationStatus, Side, TradeProfile
from app.core.models import AccountState, InstrumentSpec, MarketSnapshot, Position
from app.core.models.base import FrozenModel, Money, UtcDatetime
from app.risk.killswitch import KillSwitchState

Mode = Literal["manual", "auto"]


class Signal(FrozenModel):
    """What is being proposed. Direction is never inferred; advisory levels are only hints (FR-M3-07)."""

    direction: Side
    source: Literal["ai", "rules"]
    confidence: int | None = Field(default=None, ge=0, le=100)
    ai_reviewed: bool = True
    advisory_stop: Money | None = None
    advisory_target: Money | None = None


class DataQuality(FrozenModel):
    """Built from ``app.data.health.assess(snapshot)`` by the caller."""

    usable: bool
    blocking: tuple[str, ...] = ()


class EventRisk(FrozenModel):
    """Built from ``app.data.calendar``: ``feed_ok=False`` means blackout ran blind (fails OPEN, noted)."""

    feed_ok: bool = True
    blackout_active: bool = False
    high_impact_near: bool = False
    note: str | None = None
    events: tuple[str, ...] = ()


class PerformanceState(FrozenModel):
    week_pnl: Money = Decimal(0)  # realised + floating since the start of the trading week
    week_start_equity: Money | None = None
    peak_equity: Money | None = None
    loss_streak: int = Field(default=0, ge=0)
    orders_last_minute: int = Field(default=0, ge=0)
    breaker_open: bool = False  # broker-reject circuit breaker (Module 4) tripped


class CircuitLimits(FrozenModel):
    lower: Money
    upper: Money


class RiskInputs(FrozenModel):
    instrument: str
    signal: Signal
    mode: Mode = "manual"
    profile: TradeProfile = TradeProfile.INTRADAY
    now: UtcDatetime
    calibration: CalibrationStatus = CalibrationStatus.NOT_CALIBRATED
    account: AccountState | None = None
    positions: tuple[Position, ...] | None = None  # None = feed missing (blocks); () = known flat
    spec: InstrumentSpec | None = None
    snapshot: MarketSnapshot | None = None
    data_quality: DataQuality | None = None
    events: EventRisk | None = None
    performance: PerformanceState | None = None
    kill_switch: KillSwitchState | None = None
    product_type: str | None = None  # Dhan: MIS / CNC / NRML
    circuit: CircuitLimits | None = None
