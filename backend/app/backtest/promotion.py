"""Promotion rules (FR-M9-07): a strategy goes live only after it has earned it on paper - enforced in code, not in the UI.

``StrategyLifecycle.transition`` is the only code path that writes ``strategy.state``. Going to LIVE requires, all at once:

* a person (never automation) who acknowledges that real money is at risk;
* at least N closed paper/demo trades;
* at least D days of paper trading;
* a maximum drawdown (in R) below the threshold;
* a positive expectancy over those trades;
* a calibrated AI confidence (FR-M6-09), unless the strategy does not use the AI.

Anything else raises ``PromotionRefused`` listing every unmet criterion. Moving toward safety (live -> paused/paper,
anything -> paused) is always allowed and may be done by automation (a drawdown pause must never wait for a person).
The executor adds the second lock: it only sends to a LIVE account when the strategy is LIVE *and* the tenant/region
flags allow it (``ExecutionRequest.live_authorized``).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import select

from app.core.enums import CalibrationStatus, Environment, StrategyState
from app.core.errors import HnyzonError
from app.core.interfaces import Clock, IdGenerator, LiveGate
from app.memory.analytics import AnalyticsService
from app.memory.calibration import CalibrationService
from app.memory.metrics import compute
from app.platform import audit
from app.platform.actors import is_automated
from app.platform.db.models import PositionRecord, Strategy
from app.platform.db.session import Database

PAPER_ENVIRONMENTS = (Environment.PAPER.value, Environment.DEMO.value)
ALLOWED = {
    (StrategyState.DRAFT, StrategyState.PAPER),
    (StrategyState.PAPER, StrategyState.LIVE),
    (StrategyState.PAPER, StrategyState.PAUSED),
    (StrategyState.LIVE, StrategyState.PAUSED),
    (StrategyState.LIVE, StrategyState.PAPER),
    (StrategyState.PAUSED, StrategyState.PAPER),
    (StrategyState.PAUSED, StrategyState.LIVE),
}
SAFER = {  # moves that reduce risk: no qualification, no person required
    (StrategyState.PAPER, StrategyState.PAUSED),
    (StrategyState.LIVE, StrategyState.PAUSED),
    (StrategyState.LIVE, StrategyState.PAPER),
}


class PromotionRefused(HnyzonError):
    code = "promotion_refused"

    def __init__(self, message: str, unmet: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.unmet = unmet


@dataclass(frozen=True)
class PromotionPolicy:
    min_paper_trades: int = 30
    min_paper_days: int = 14
    max_drawdown_r: Decimal = Decimal(8)
    require_positive_expectancy: bool = True
    require_calibration: bool = True


@dataclass(frozen=True)
class Criterion:
    name: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class Qualification:
    criteria: tuple[Criterion, ...]

    @property
    def qualified(self) -> bool:
        return all(c.ok for c in self.criteria)

    @property
    def unmet(self) -> tuple[str, ...]:
        return tuple(f"{c.name}: {c.detail}" for c in self.criteria if not c.ok)

    def as_dict(self) -> dict[str, object]:
        return {
            "qualified": self.qualified,
            "criteria": [{"name": c.name, "ok": c.ok, "detail": c.detail} for c in self.criteria],
        }


class StrategyLifecycle:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        ids: IdGenerator,
        analytics: AnalyticsService,
        calibration: CalibrationService,
        policy: PromotionPolicy | None = None,
        live_gate: LiveGate | None = None,
    ) -> None:
        self._gate = live_gate
        self._db, self._clock, self._ids = db, clock, ids
        self._analytics, self._calibration = analytics, calibration
        self.policy = policy or PromotionPolicy()

    async def evaluate(self, tenant_id: uuid.UUID, strategy_id: uuid.UUID) -> Qualification:
        p = self.policy
        async with self._db.session(tenant_id) as s:
            paper = {
                (row.decision_id, row.opened_at)
                for row in (
                    await s.execute(
                        select(PositionRecord).where(
                            PositionRecord.strategy_id == strategy_id,
                            PositionRecord.environment.in_(PAPER_ENVIRONMENTS),
                            PositionRecord.status == "closed",
                        )
                    )
                ).scalars()
            }
        ids = {str(decision) for decision, _ in paper}
        trades = [
            t for t in await self._analytics.ai_trades(tenant_id, strategy_id) if t.trade_id in ids
        ]
        metrics = compute(trades, min_sample=p.min_paper_trades)
        criteria = [
            Criterion("paper_trades", len(trades) >= p.min_paper_trades, f"{len(trades)} closed paper trades, need {p.min_paper_trades}")
        ]  # fmt: skip
        first = min((opened for _, opened in paper), default=None)
        days = (self._clock.now() - first) / timedelta(days=1) if first else 0.0
        criteria.append(
            Criterion(
                "paper_days",
                days >= p.min_paper_days,
                f"{days:.1f} days of paper trading, need {p.min_paper_days}",
            )
        )
        criteria.append(
            Criterion("drawdown", trades != [] and metrics.max_drawdown_r < p.max_drawdown_r,
                      f"max drawdown {metrics.max_drawdown_r} R, limit {p.max_drawdown_r} R" if trades else "no trades to measure")
        )  # fmt: skip
        if p.require_positive_expectancy:
            ok = metrics.expectancy_r is not None and metrics.expectancy_r > 0
            criteria.append(
                Criterion(
                    "expectancy",
                    ok,
                    f"expectancy {metrics.expectancy_r} R per trade, must be above 0",
                )
            )
        if p.require_calibration:
            status = await self._calibration.status(tenant_id, strategy_id)
            criteria.append(
                Criterion(
                    "calibration",
                    status is CalibrationStatus.CALIBRATED,
                    f"AI confidence is {status.value}",
                )
            )
        return Qualification(tuple(criteria))

    async def transition(
        self,
        tenant_id: uuid.UUID,
        strategy_id: uuid.UUID,
        to: StrategyState,
        *,
        actor: str,
        acknowledge_real_money: bool = False,
    ) -> Strategy:
        async with self._db.session(tenant_id) as s:
            strategy = (
                await s.execute(select(Strategy).where(Strategy.id == strategy_id))
            ).scalar_one_or_none()
            if strategy is None:
                raise PromotionRefused("unknown strategy")
            current = StrategyState(strategy.state)
        if current is to:
            return strategy
        if (current, to) not in ALLOWED:
            raise PromotionRefused(f"a strategy cannot go from {current.value} to {to.value}")
        qualification: Qualification | None = None
        if (current, to) not in SAFER and to is StrategyState.LIVE:
            if is_automated(actor):
                raise PromotionRefused(
                    "going live needs a person; automation cannot promote a strategy"
                )
            if not acknowledge_real_money:
                raise PromotionRefused(
                    "going live needs an explicit acknowledgement that real money is at risk"
                )
            if self._gate is not None:
                venue = str((strategy.config or {}).get("broker_key") or "").split("-")[0]
                if (
                    venue != "paper"
                ):  # a paper broker moves no real money, so there is nothing to clear
                    blockers = await self._gate.live_blockers(tenant_id, venue or "unknown")
                    if blockers:
                        raise PromotionRefused(
                            "live trading is not cleared: " + "; ".join(blockers), tuple(blockers)
                        )
            qualification = await self.evaluate(tenant_id, strategy_id)
            if not qualification.qualified:
                raise PromotionRefused(
                    "the strategy has not earned live trading: " + "; ".join(qualification.unmet),
                    qualification.unmet,
                )
        async with self._db.session(tenant_id) as s:
            row = (await s.execute(select(Strategy).where(Strategy.id == strategy_id))).scalar_one()
            row.state = to.value
        await audit.append(
            self._db, tenant_id, self._clock, self._ids, actor=actor, action="strategy.state_changed", target=str(strategy_id),
            before={"state": current.value}, after={"state": to.value, "qualification": qualification.as_dict() if qualification else None},
        )  # fmt: skip
        return row
