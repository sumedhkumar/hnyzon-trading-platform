"""Assemble ``RiskInputs`` from the REAL world (live account, positions, spec, limits, switches, history).

This is the seam between the (untrusted-ish) AI verdict and the deterministic risk engine. Anything it cannot obtain
raises ``RiskInputUnavailableError`` and the pipeline BLOCKS the trade, naming the missing input (fail closed): a trade is
never sized against a guessed balance, a guessed position list or a made-up limit.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from sqlalchemy import func, select

from app.brokers.registry import BrokerRegistry
from app.core.enums import CalibrationStatus, TradeProfile
from app.core.errors import HnyzonError
from app.core.interfaces import Clock
from app.core.models import MarketSnapshot, TriggerEvent, Verdict
from app.core.strategy_config import StrategyConfig
from app.data.calendar import BlackoutResult
from app.data.health import DataHealth
from app.execution.killswitch_store import KillSwitchStore
from app.pipeline.track_record import DbTrackRecord
from app.platform.db.models import OrderIntentRow
from app.platform.db.session import Database
from app.platform.equity import EquityStore
from app.platform.risk_limits import RiskLimitsRepository
from app.risk.inputs import DataQuality, EventRisk, PerformanceState, RiskInputs, Signal
from app.risk.limits import RiskLimits


class RiskInputUnavailableError(HnyzonError):
    code = "risk_input_unavailable"


def _alert_level(raw: dict[str, Any], *keys: str) -> Decimal | None:
    """A positive, finite price from the alert payload (TradingView sends numbers as text); anything else is ignored."""
    for key in keys:
        value = raw.get(key)
        if value is None or isinstance(value, bool):
            continue
        try:
            price = Decimal(str(value).strip())
        except (InvalidOperation, ValueError):
            continue
        if price.is_finite() and price > 0:
            return price
    return None


class CalibrationSource(Protocol):
    async def status(self, tenant_id: uuid.UUID, strategy_id: uuid.UUID) -> CalibrationStatus: ...


class UncalibratedSource:
    """Until Module 6 measures calibration, nothing is trusted to run unattended (FR-M6-09)."""

    async def status(self, tenant_id: uuid.UUID, strategy_id: uuid.UUID) -> CalibrationStatus:
        return CalibrationStatus.NOT_CALIBRATED


@dataclass(frozen=True)
class RiskBundle:
    inputs: RiskInputs
    limits: RiskLimits
    broker_key: str


class RiskInputsAssembler:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        registry: BrokerRegistry,
        limits: RiskLimitsRepository,
        kill_switches: KillSwitchStore,
        equity: EquityStore,
        track: DbTrackRecord,
        calibration: CalibrationSource | None = None,
    ) -> None:
        self._db, self._clock, self._registry = db, clock, registry
        self._limits, self._ks, self._equity, self._track = limits, kill_switches, equity, track
        self._calibration = calibration or UncalibratedSource()

    async def build(
        self,
        *,
        tenant_id: uuid.UUID,
        strategy_id: uuid.UUID,
        cfg: StrategyConfig,
        event: TriggerEvent,
        verdict: Verdict,
        snapshot: MarketSnapshot,
        health: DataHealth,
        blackout: BlackoutResult,
        profile: TradeProfile,
    ) -> RiskBundle:
        if cfg.broker_key is None:
            raise RiskInputUnavailableError(
                "the strategy has no broker account linked", missing_input="broker_key"
            )
        if verdict.direction is None:
            raise RiskInputUnavailableError(
                "the verdict has no direction", missing_input="direction"
            )
        try:
            handle = self._registry.get(cfg.broker_key)
        except Exception:
            raise RiskInputUnavailableError(
                f"broker '{cfg.broker_key}' is not linked", missing_input="broker"
            ) from None
        now = self._clock.now()
        try:
            account = await handle.broker.account()
            positions = tuple(await handle.broker.positions())
            spec = await handle.broker.instrument_spec(event.instrument)
        except Exception as exc:
            raise RiskInputUnavailableError(
                f"broker data unavailable ({type(exc).__name__})", missing_input="broker_state"
            ) from None
        await self._equity.record(tenant_id, account)
        peak = await self._equity.peak(tenant_id, account.account_ref, account.equity)
        week_start = await self._equity.week_start_equity(
            tenant_id, account.account_ref, account.balance
        )
        limits = await self._limits.effective_for(tenant_id, strategy_id)
        kill = await self._ks.effective(tenant_id, strategy_id)
        levels = verdict.advisory_levels
        # Levels sent by the TradingView alert (the user's own strategy) win over the model's suggestion. They are still
        # only advisory: compute_levels() rejects them if on the wrong side or outside the ATR / reward:risk bounds.
        tv_stop = _alert_level(event.raw, "stop", "sl", "stop_loss")
        tv_target = _alert_level(event.raw, "target", "tp", "take_profit")
        signal = Signal(
            direction=verdict.direction, source="ai" if verdict.ai_reviewed else "rules",
            confidence=verdict.confidence if verdict.ai_reviewed else None, ai_reviewed=verdict.ai_reviewed,
            advisory_stop=tv_stop if tv_stop is not None else (levels.stop if levels else None),
            advisory_target=tv_target if tv_target is not None else (levels.target if levels else None),
        )  # fmt: skip
        inputs = RiskInputs(
            instrument=event.instrument, signal=signal, mode=cfg.execution_mode, profile=profile, now=now,
            calibration=await self._calibration.status(tenant_id, strategy_id), account=account, positions=positions,
            spec=spec, snapshot=snapshot, data_quality=DataQuality(usable=health.usable, blocking=health.blocking),
            events=EventRisk(
                feed_ok=blackout.feed_ok, blackout_active=blackout.blocked, high_impact_near=bool(blackout.events),
                note=blackout.note, events=tuple(e.title for e in blackout.events),
            ),
            performance=PerformanceState(
                week_pnl=account.equity - week_start, week_start_equity=week_start, peak_equity=peak,
                loss_streak=await self._track.loss_streak(tenant_id, strategy_id),
                orders_last_minute=await self._orders_since(tenant_id, now - timedelta(seconds=60)),
            ),
            kill_switch=kill, product_type=cfg.product_type,
        )  # fmt: skip
        return RiskBundle(inputs, limits, cfg.broker_key)

    async def _orders_since(self, tenant_id: uuid.UUID, since: datetime) -> int:
        async with self._db.session(tenant_id) as s:
            return int(
                (
                    await s.execute(
                        select(func.count())
                        .select_from(OrderIntentRow)
                        .where(OrderIntentRow.created_at >= since)
                    )
                ).scalar_one()
            )
