"""Replay engine (FR-M9-01/03): historical bars and triggers through the SAME pipeline, executor and paper broker as live.

The engine owns nothing but time. It steps a ``FakeClock`` bar by bar; for each completed bar it

1. moves the simulated market through the bar (open -> adverse extreme -> favourable extreme -> close) so stops and targets that
   were hit INSIDE the bar fire, in the pessimistic order (a bar that touches both stop and target counts as a stop);
2. lets the reconciler record outcomes for positions the market closed;
3. fires the strategy's trigger source (recorded alerts or the sandboxed rule) for that bar's close and dispatches each trigger
   through the unchanged trigger dispatcher -> decision pipeline -> risk engine -> executor -> PaperBroker;
4. resolves the rules-only baselines that the new bars settled.

Everything the pipeline reads is point-in-time: data providers are wrapped so each read is pinned to the replay clock and a
provider that returns anything newer raises ``LookAheadError`` (FR-M9-03). Replay can only execute on a ``PaperBroker``.

Honest limits, repeated in every report: a replay with an LLM in the loop is a *simulation of a model that may have seen the
period in its training data* and is not evidence of future performance (``LLM_BACKTEST_CAVEAT``).
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from sqlalchemy import select

from app.backtest.cache import CacheStats
from app.backtest.costs import RATES_NOTE
from app.brokers.paper import PaperBroker
from app.core.clock import FakeClock
from app.core.enums import Side, Venue
from app.core.instruments import InstrumentMaster
from app.core.interfaces import MarketDataProvider
from app.core.logging import get_logger
from app.core.models import Candle, InstrumentSpec
from app.core.models.ops import Tick
from app.data.providers.base import PitGuardedProvider, timeframe_delta
from app.memory.analytics import ABReport, AnalyticsService
from app.memory.metrics import Metrics, compute
from app.platform.db.models import (
    DecisionRow,
    OrderIntentRow,
    OutcomeRow,
    RiskDecisionRow,
    TriggerEventRow,
)
from app.platform.db.session import Database
from app.triggers.ingest import IngestResult, TriggerIngestor
from app.triggers.normalize import NormalizedSignal
from app.triggers.queue import TriggerJob

log = get_logger(__name__)
ZERO = Decimal(0)

LLM_BACKTEST_CAVEAT = (
    "LLM backtests are simulations, not evidence. The model may have seen this period in its training data, its answers can "
    "differ from run to run unless they are cached (cached answers are labelled 'cached judgment'), and fills, spreads and "
    "costs are modelled, not real. Treat a good result as a reason to paper-trade, never as a forecast."
)

FireFn = Callable[[datetime], Awaitable[Sequence[uuid.UUID]]]
QuoteFn = Callable[[datetime], Awaitable[Tick]]
BarHook = Callable[[datetime], Awaitable[None]]


class JobHandler(Protocol):
    async def handle(self, job: TriggerJob) -> object: ...


class Reconcile(Protocol):
    async def run_once(self, tenant_id: uuid.UUID) -> object: ...


class ResolveBaselines(Protocol):
    async def resolve_open(self, tenant_id: uuid.UUID) -> int: ...


class ReplayFeed:
    """The paper broker's quote source during replay: whatever the engine last set, stamped with the replay clock."""

    name = "replay-feed"
    execution_grade = True

    def __init__(
        self,
        clock: FakeClock,
        master: InstrumentMaster | None = None,
        *,
        venue: Venue = Venue.MT5,
        spread_ticks: int = 2,
    ) -> None:
        self._clock = clock
        self._master = master or InstrumentMaster.from_yaml()
        self._venue, self._spread_ticks = venue, spread_ticks
        self._mid: dict[str, Decimal] = {}

    def _spec(self, symbol: str) -> InstrumentSpec:
        return self._master.resolve(self._master.normalize(symbol), self._venue)

    def set_price(self, symbol: str, price: Decimal) -> None:
        self._mid[self._master.normalize(symbol)] = price

    async def tick(self, symbol: str, *, as_of: datetime | None = None) -> Tick:
        canonical = self._master.normalize(symbol)
        price = self._mid[canonical]
        half = self._spec(canonical).tick_size * self._spread_ticks
        return Tick(instrument=canonical, bid=price, ask=price + half, time=self._clock.now())

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> Sequence[Candle]:
        return []

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        return self._spec(symbol)


class ClockGuardedProvider:
    """Point-in-time guard (FR-M9-03): pins every read to the replay clock and fails loudly on a future bar or tick.

    ``PitGuardedProvider`` verifies reads that name an ``as_of``; the pipeline's live-style reads do not, so this wrapper
    supplies the replay clock as the ``as_of`` and the guard checks the answer.
    """

    def __init__(self, inner: MarketDataProvider, clock: FakeClock) -> None:
        self._guard = PitGuardedProvider(inner)
        self._clock = clock
        self.name = self._guard.name
        self.execution_grade = self._guard.execution_grade

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> Sequence[Candle]:
        return await self._guard.ohlcv(symbol, timeframe, n, as_of=as_of or self._clock.now())

    async def tick(self, symbol: str, *, as_of: datetime | None = None) -> Tick:
        return await self._guard.tick(symbol, as_of=as_of or self._clock.now())

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        return await self._guard.instrument_spec(symbol)


def bar_path(bar: Candle, *, longs_open: bool) -> list[Decimal]:
    """The price path through one bar. Pessimistic: the extreme AGAINST the open positions comes first."""
    return (
        [bar.open, bar.low, bar.high, bar.close]
        if longs_open
        else [bar.open, bar.high, bar.low, bar.close]
    )


# ---- trigger sources --------------------------------------------------------------------------------------------------
def recorded_signals(
    ingestor: TriggerIngestor, tenant_id: uuid.UUID, signals: Sequence[tuple[datetime, NormalizedSignal]]
) -> FireFn:  # fmt: skip
    """Historical alerts: each ``(fire_time, signal)`` is ingested once, when the replay clock reaches ``fire_time``."""
    pending = sorted(signals, key=lambda pair: pair[0])
    cursor = [0]

    async def fire(now: datetime) -> list[uuid.UUID]:
        out: list[uuid.UUID] = []
        while cursor[0] < len(pending) and pending[cursor[0]][0] <= now:
            result: IngestResult = await ingestor.ingest(tenant_id, pending[cursor[0]][1])
            cursor[0] += 1
            if result.trigger_id is not None and result.outcome in ("accepted", "queued"):
                out.append(result.trigger_id)
        return out

    return fire


def rule_signals(runner: object, tenant_id: uuid.UUID, strategy_id: uuid.UUID) -> FireFn:
    """The strategy's sandboxed rule, evaluated on each completed bar exactly as in live operation."""

    async def fire(now: datetime) -> list[uuid.UUID]:
        run = await runner.run_strategy(tenant_id, strategy_id)  # type: ignore[attr-defined]
        ingest = run.ingest
        if (
            ingest is not None
            and ingest.trigger_id is not None
            and ingest.outcome in ("accepted", "queued")
        ):
            return [ingest.trigger_id]
        return []

    return fire


# ---- the report -------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class ReplayDecision:
    bar_time: datetime
    take: bool
    direction: str | None
    confidence: int | None
    risk_action: str | None
    size: Decimal | None
    sl: Decimal | None
    tp: Decimal | None
    executed: bool
    r_multiple: Decimal | None
    cached_judgment: bool
    block_reason: str | None

    def key(self) -> list[object]:
        """What must reproduce exactly (cached-or-not is deliberately excluded)."""
        return [self.bar_time.isoformat(), self.take, self.direction, self.confidence, self.risk_action, str(self.size),
                str(self.sl), str(self.tp), self.executed, str(self.r_multiple), self.block_reason]  # fmt: skip


@dataclass
class ReplayReport:
    bars: int
    triggers: int
    decisions: list[ReplayDecision]
    metrics: Metrics
    ab: ABReport | None = None
    cache_hits: int = 0
    cache_misses: int = 0
    notes: list[str] = field(default_factory=list)
    caveat: str = LLM_BACKTEST_CAVEAT
    cost_note: str = RATES_NOTE

    @property
    def fingerprint(self) -> str:
        blob = json.dumps([d.key() for d in self.decisions], sort_keys=True)
        return hashlib.sha256(blob.encode()).hexdigest()

    @property
    def cached_decisions(self) -> int:
        return sum(1 for d in self.decisions if d.cached_judgment)

    def as_dict(self) -> dict[str, object]:
        return {
            "bars": self.bars, "triggers": self.triggers, "decisions": len(self.decisions), "executed": sum(1 for d in self.decisions if d.executed),
            "cached_decisions": self.cached_decisions, "cache": {"hits": self.cache_hits, "misses": self.cache_misses},
            "fingerprint": self.fingerprint, "metrics": self.metrics.as_dict(), "ab": self.ab.summary if self.ab else None,
            "caveat": self.caveat, "cost_note": self.cost_note, "notes": self.notes,
        }  # fmt: skip


class ReplayEngine:
    def __init__(
        self,
        *,
        db: Database,
        clock: FakeClock,
        tenant_id: uuid.UUID,
        strategy_id: uuid.UUID,
        instrument: str,
        timeframe: str,
        bars: Sequence[Candle],
        feed: ReplayFeed,
        broker: PaperBroker,
        fire: FireFn,
        dispatcher: JobHandler,
        reconciler: Reconcile | None = None,
        baselines: ResolveBaselines | None = None,
        quote: QuoteFn | None = None,
        after_bar: BarHook | None = None,
        cache_stats: CacheStats | None = None,
    ) -> None:
        if not isinstance(broker, PaperBroker):
            raise TypeError("replay can only execute on a PaperBroker")
        self._db, self._clock, self._tenant, self._strategy = db, clock, tenant_id, strategy_id
        self._instrument, self._tf = instrument, timeframe
        self._bars = sorted(bars, key=lambda b: b.time)
        self._feed, self._broker, self._fire, self._dispatcher = feed, broker, fire, dispatcher
        self._reconciler, self._baselines, self._quote = reconciler, baselines, quote
        self._after_bar, self._cache = after_bar, cache_stats

    async def run(self, start: datetime, end: datetime) -> ReplayReport:
        tf = timeframe_delta(self._tf)
        steps = [b for b in self._bars if start <= b.time + tf <= end]
        notes: list[str] = []
        if not steps:
            notes.append("no bars fall inside the requested window")
        triggers = 0
        for bar in steps:
            close_time = bar.time + tf
            self._clock.set(close_time)
            await self._walk(bar)
            if self._reconciler is not None:
                await self._reconciler.run_once(self._tenant)
            await self._set_quote(bar, close_time)
            for trigger_id in await self._fire(close_time):
                triggers += 1
                await self._dispatcher.handle(TriggerJob(self._tenant, trigger_id))
            if self._after_bar is not None:
                await self._after_bar(close_time)
            if self._baselines is not None:
                await self._baselines.resolve_open(self._tenant)
        if self._reconciler is not None:
            await self._reconciler.run_once(self._tenant)
        decisions = await self._decisions(start, end)
        analytics = AnalyticsService(self._db)
        trades = await analytics.ai_trades(self._tenant, self._strategy)
        in_window = [t for t in trades if start <= t.opened_at <= end]
        return ReplayReport(
            bars=len(steps), triggers=triggers, decisions=decisions, metrics=compute(in_window),
            ab=await analytics.ab(self._tenant, self._strategy, since=start),
            cache_hits=self._cache.hits if self._cache else 0, cache_misses=self._cache.misses if self._cache else 0, notes=notes,
        )  # fmt: skip

    async def _walk(self, bar: Candle) -> None:
        positions = [p for p in await self._broker.positions() if p.instrument == self._instrument]
        longs = not positions or any(p.side is Side.BUY for p in positions)
        for price in bar_path(bar, longs_open=longs):
            self._feed.set_price(self._instrument, price)
            await self._broker.process()

    async def _set_quote(self, bar: Candle, close_time: datetime) -> None:
        if self._quote is not None:
            tick = await self._quote(close_time)
            self._feed.set_price(self._instrument, tick.bid)
        else:
            self._feed.set_price(self._instrument, bar.close)

    async def _decisions(self, start: datetime, end: datetime) -> list[ReplayDecision]:
        async with self._db.session(self._tenant) as s:
            rows = (
                await s.execute(
                    select(DecisionRow, TriggerEventRow.bar_time)
                    .join(TriggerEventRow, TriggerEventRow.id == DecisionRow.trigger_id)
                    .where(DecisionRow.strategy_id == self._strategy, DecisionRow.created_at >= start, DecisionRow.created_at <= end)
                    .order_by(DecisionRow.created_at, DecisionRow.id)
                )
            ).all()  # fmt: skip
            risks = {r.decision_id: r for r in (await s.execute(select(RiskDecisionRow))).scalars()}
            intents = {i.decision_id for i in (await s.execute(select(OrderIntentRow))).scalars()}
            outcomes = {o.decision_id: o for o in (await s.execute(select(OutcomeRow))).scalars()}
        out: list[ReplayDecision] = []
        for d, bar_time in rows:
            payload = d.verdict or {}
            verdict = payload.get("verdict") or {}
            risk, outcome = risks.get(d.id), outcomes.get(d.id)
            out.append(
                ReplayDecision(
                    bar_time=bar_time or d.created_at,
                    take=bool(d.take),
                    direction=verdict.get("direction"),
                    confidence=d.confidence,
                    risk_action=risk.action if risk else None,
                    size=risk.size if risk else None,
                    sl=risk.sl if risk else None,
                    tp=risk.tp if risk else None,
                    executed=d.id in intents,
                    r_multiple=outcome.r_multiple if outcome else None,
                    cached_judgment="cached_judgment" in payload,
                    block_reason=d.block_reason,
                )  # fmt: skip
            )
        return out
