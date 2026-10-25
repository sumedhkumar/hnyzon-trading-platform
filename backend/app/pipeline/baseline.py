"""The rules-only BASELINE (FR-M5-04): what the system would have done WITHOUT the AI, measured with the same risk engine.

For every trigger that carries a direction, the pipeline asks the risk engine for the trade a rules-only strategy would
take (same limits, same sizing, same stops) and stores it - including triggers the AI declined or that were blocked. The
``BaselineResolver`` later walks the real price path forward from the decision to find how that hypothetical trade ended
(stop, target or time exit), so "did the AI avoid losers or winners?" is a measured fact, not an opinion.

Conservative conventions (all stated, none hidden): a bar that touches both stop and target counts as a STOP; a gap through
the stop fills at the bar's open (worse); no slippage or fees unless a ``fee_fn`` is supplied (gross R by default).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.core.enums import OutcomeResult, RiskAction, Side, TradeProfile
from app.core.interfaces import Clock, MarketDataProvider
from app.core.logging import get_logger
from app.core.models import Candle, InstrumentSpec, MarketSnapshot, TriggerEvent
from app.core.strategy_config import StrategyConfig
from app.data.health import DataHealth
from app.data.providers.base import timeframe_delta
from app.execution.outcomes import classify
from app.pipeline.risk_inputs import RiskInputsAssembler, RiskInputUnavailableError
from app.platform.db.models import BaselineResultRow, Strategy
from app.platform.db.session import Database
from app.risk.engine import assess
from app.risk.profiles import profile_spec

log = get_logger(__name__)
ZERO = Decimal(0)
FeeFn = Callable[
    [Decimal, Decimal, Decimal, InstrumentSpec], Decimal
]  # entry, exit, size, spec -> round-trip fees


@dataclass
class BaselineSim:
    would_take: bool
    direction: Side | None = None
    size: Decimal | None = None
    sl: Decimal | None = None
    tp: Decimal | None = None
    entry_price: Decimal | None = None
    risk_amount: Decimal | None = None
    reasons: list[str] = field(default_factory=list)


async def simulate_baseline(
    assembler: RiskInputsAssembler, *, tenant_id: uuid.UUID, cfg: StrategyConfig, event: TriggerEvent, snapshot: MarketSnapshot,
    health: DataHealth, blackout: object, profile: TradeProfile,
) -> BaselineSim | None:  # fmt: skip
    """The risk engine's answer for a rules-only signal in the trigger's direction (None when it cannot be computed)."""
    from app.agents.judge import rules_only_verdict

    if event.direction is None:
        return None
    try:
        bundle = await assembler.build(
            tenant_id=tenant_id, strategy_id=event.strategy_id, cfg=cfg, event=event, verdict=rules_only_verdict(event, "baseline"),
            snapshot=snapshot, health=health, blackout=blackout, profile=profile,  # type: ignore[arg-type]
        )  # fmt: skip
    except RiskInputUnavailableError as exc:
        log.info("baseline_unavailable", reason=exc.message)
        return None
    # the baseline is the unattended rules-only trade: same engine, manual mode so confidence gates never hide a veto reason
    risk = assess(bundle.inputs, bundle.limits)
    taken = risk.action is not RiskAction.VETO
    reasons = [f"{r.rule}: {r.detail}" for r in risk.reasons if r.outcome in ("veto", "reduce")][:6]
    if not taken:
        return BaselineSim(False, event.direction, reasons=reasons)
    return BaselineSim(
        True,
        event.direction,
        risk.size,
        risk.sl,
        risk.tp,
        risk.entry_price,
        risk.risk_amount,
        reasons,
    )


def pnl_for(
    side: Side, entry: Decimal, exit_: Decimal, size: Decimal, spec: InstrumentSpec
) -> Decimal:
    move = exit_ - entry if side is Side.BUY else entry - exit_
    return move / spec.tick_size * spec.tick_value * size


@dataclass(frozen=True)
class Exit:
    price: Decimal
    reason: str  # sl | tp | time
    time: datetime


def walk_forward(
    side: Side, entry: Decimal, sl: Decimal, tp: Decimal | None, bars: list[Candle], opened_at: datetime, max_hold: timedelta,
    tf: timedelta,
) -> Exit | None:  # fmt: skip
    """First exit along the bars, or None while the trade would still be open."""
    for bar in bars:
        if side is Side.BUY:
            if bar.low <= sl:
                return Exit(min(sl, bar.open), "sl", bar.time + tf)
            if tp is not None and bar.high >= tp:
                return Exit(tp, "tp", bar.time + tf)
        else:
            if bar.high >= sl:
                return Exit(max(sl, bar.open), "sl", bar.time + tf)
            if tp is not None and bar.low <= tp:
                return Exit(tp, "tp", bar.time + tf)
        if bar.time + tf - opened_at >= max_hold:
            return Exit(bar.close, "time", bar.time + tf)
    return None


class BaselineResolver:
    def __init__(
        self, db: Database, clock: Clock, provider: MarketDataProvider, spec_for: Callable[[str], Awaitable[InstrumentSpec]],
        *, fee_fn: FeeFn | None = None, history_bars: int = 400,
    ) -> None:  # fmt: skip
        self._db, self._clock, self._provider, self._spec_for = db, clock, provider, spec_for
        self._fee_fn, self._bars = fee_fn, history_bars

    async def resolve_open(self, tenant_id: uuid.UUID) -> int:
        """Resolve every hypothetical trade whose path is now known. Idempotent; returns how many were closed."""
        resolved = 0
        async with self._db.session(tenant_id) as s:
            rows = (
                (
                    await s.execute(
                        select(BaselineResultRow).where(
                            BaselineResultRow.would_take.is_(True),
                            BaselineResultRow.resolved_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            profiles = {
                sid: TradeProfile(p)
                for sid, p in (await s.execute(select(Strategy.id, Strategy.profile))).all()
            }
            now = self._clock.now()
            for row in rows:
                if None in (
                    row.entry_price,
                    row.sl,
                    row.size,
                    row.risk_amount,
                    row.opened_at,
                    row.instrument,
                    row.timeframe,
                    row.direction,
                ):
                    continue
                assert (
                    row.entry_price
                    and row.sl
                    and row.size
                    and row.risk_amount
                    and row.opened_at
                    and row.instrument
                    and row.timeframe
                    and row.direction
                )
                tf = timeframe_delta(row.timeframe)
                candles = await self._provider.ohlcv(
                    row.instrument, row.timeframe, self._bars, as_of=now
                )
                bars = [c for c in candles if c.time >= row.opened_at]
                profile = profiles.get(row.strategy_id) if row.strategy_id else None
                hold = timedelta(
                    minutes=profile_spec(profile or TradeProfile.INTRADAY).max_hold_minutes
                )
                side = Side(row.direction)
                exit_ = walk_forward(
                    side, row.entry_price, row.sl, row.tp, bars, row.opened_at, hold, tf
                )
                if exit_ is None:
                    continue
                spec = await self._spec_for(row.instrument)
                gross = pnl_for(side, row.entry_price, exit_.price, row.size, spec)
                fees = (
                    self._fee_fn(row.entry_price, exit_.price, row.size, spec)
                    if self._fee_fn
                    else ZERO
                )
                net = gross - fees
                r = (net / row.risk_amount).quantize(Decimal("0.0001"))
                row.result, row.r_multiple, row.pnl = classify(r).value, r, net
                row.exit_price, row.exit_reason, row.resolved_at = (
                    exit_.price,
                    exit_.reason,
                    exit_.time,
                )
                resolved += 1
        return resolved


_ = OutcomeResult  # result strings are OutcomeResult values
