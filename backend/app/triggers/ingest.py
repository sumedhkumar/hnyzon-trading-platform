"""Trigger ingestion: resolve -> gate -> dedupe -> budget -> persist -> enqueue (FR-M2-04/05/07).

Nothing is dropped silently. Every outcome (accepted, deduplicated, queued, blocked, ignored) is
persisted or returned with a user-visible reason, and duplicates are counted on the original row.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.enums import StrategyState, TriggerMode, TriggerStatus
from app.core.errors import UnknownInstrumentError
from app.core.instruments import InstrumentMaster
from app.core.interfaces import Clock, IdGenerator
from app.core.logging import get_logger
from app.core.models import TriggerEvent
from app.data.market_hours import MarketHours
from app.platform.db.models import Strategy
from app.platform.kv import KeyValueStore
from app.triggers.budget import BudgetChecker, BudgetDecision, BudgetPolicy, next_midnight
from app.triggers.metrics import TriggerMetrics
from app.triggers.normalize import NormalizedSignal, TriggerRejectedError, dedupe_key
from app.triggers.queue import TaskQueue, TriggerJob
from app.triggers.store import TriggerStore

log = get_logger(__name__)
Outcome = Literal["accepted", "deduplicated", "queued", "blocked", "ignored"]
SEEN_TTL = 120.0
# Why the tenant's plan stops AI work for the rest of the day (None = no limit reached). Wired by the composition root.
PlanGuard = Callable[[uuid.UUID], Awaitable[str | None]]


@dataclass(frozen=True)
class IngestResult:
    outcome: Outcome
    trigger_id: uuid.UUID | None = None
    status: str | None = None
    reason: str | None = None
    duplicate_count: int = 0
    bypassed: bool = False


async def resolve_strategy(session: AsyncSession, ref: str) -> Strategy:
    """Strategy by id or by (unambiguous) name, within the caller's tenant."""
    try:
        sid = uuid.UUID(ref)
    except ValueError:
        rows = (await session.execute(select(Strategy).where(Strategy.name == ref))).scalars().all()
    else:
        rows = (await session.execute(select(Strategy).where(Strategy.id == sid))).scalars().all()
    if not rows:
        raise TriggerRejectedError("unknown_strategy", f"no strategy {ref!r}")
    if len(rows) > 1:
        raise TriggerRejectedError(
            "ambiguous_strategy", f"{len(rows)} strategies are named {ref!r}; use its id"
        )
    return rows[0]


class TriggerIngestor:
    def __init__(
        self,
        store: TriggerStore,
        queue: TaskQueue,
        kv: KeyValueStore,
        master: InstrumentMaster,
        hours: MarketHours,
        settings: Settings,
        clock: Clock,
        ids: IdGenerator,
        *,
        budget: BudgetChecker | None = None,
        metrics: TriggerMetrics | None = None,
        plan_guard: PlanGuard | None = None,
    ) -> None:
        self._store, self._queue, self._kv = store, queue, kv
        self._master, self._hours, self._settings = master, hours, settings
        self._clock, self._ids = clock, ids
        self._budget = budget or BudgetChecker()
        self._metrics = metrics
        self._plan_guard = plan_guard

    def _calendar(self, instrument: str) -> str:
        venues = self._master.venues_for(instrument)
        return self._master.resolve(instrument, venues[0]).hours_calendar

    def _count(self, result: IngestResult) -> IngestResult:
        if self._metrics is not None:
            self._metrics.ingested.labels(result.outcome).inc()
        return result

    async def ingest(self, tenant_id: uuid.UUID, signal: NormalizedSignal) -> IngestResult:
        if signal.ignored:
            return self._count(IngestResult("ignored", reason=signal.ignored))
        async with self._store.tx(tenant_id) as tx:
            strategy = await resolve_strategy(tx.session, signal.strategy_ref)
            strategy_id = strategy.id
            self._check_matches_strategy(strategy, signal)
        key = dedupe_key(strategy_id, signal)
        marker = f"seen:{tenant_id}:{key}"
        if await self._kv.get(marker) is not None:  # cheap path for repeated polls of one bar
            hit = await self._bump(tenant_id, key)
            if hit is not None:
                return self._count(hit)
        try:
            result = await self._insert_and_route(tenant_id, strategy_id, signal, key)
        except IntegrityError:  # a concurrent identical arrival won the unique constraint
            hit = await self._bump(tenant_id, key)
            if hit is None:
                raise
            return self._count(hit)
        await self._kv.set_if_absent(marker, "1", ttl=SEEN_TTL)
        return self._count(result)

    def _check_matches_strategy(self, strategy: Strategy, signal: NormalizedSignal) -> None:
        """A strategy trades one instrument on one timeframe (v1): anything else is a config error."""
        try:
            expected = self._master.normalize(strategy.instrument)
        except UnknownInstrumentError:
            raise TriggerRejectedError(
                "strategy_instrument_unknown",
                f"strategy trades unmapped instrument {strategy.instrument!r}",
            ) from None
        if signal.instrument != expected:
            raise TriggerRejectedError(
                "instrument_mismatch",
                f"strategy {strategy.name!r} trades {expected}, signal says {signal.instrument}",
            )
        if signal.timeframe != strategy.timeframe.upper():
            raise TriggerRejectedError(
                "timeframe_mismatch",
                f"strategy {strategy.name!r} runs on {strategy.timeframe}, signal says {signal.timeframe}",
            )

    async def _bump(self, tenant_id: uuid.UUID, key: str) -> IngestResult | None:
        async with self._store.tx(tenant_id) as tx:
            row = await tx.by_dedupe(key)
            if row is None:
                return None
            count = await tx.bump_duplicate(row)
            return IngestResult(
                "deduplicated", row.id, row.status,
                f"duplicate of trigger {row.id} (seen {count + 1} times)", count,
            )  # fmt: skip

    async def _insert_and_route(
        self, tenant_id: uuid.UUID, strategy_id: uuid.UUID, signal: NormalizedSignal, key: str
    ) -> IngestResult:  # fmt: skip
        now = self._clock.now()
        enqueue: TriggerJob | None = None
        bypassed = False
        plan_reason = await self._plan_guard(tenant_id) if self._plan_guard else None
        async with self._store.tx(tenant_id) as tx:
            strategy = (
                await tx.session.execute(select(Strategy).where(Strategy.id == strategy_id))
            ).scalar_one()
            cfg = strategy.config or {}
            event = TriggerEvent(
                id=self._ids.new_id(), tenant_id=tenant_id, strategy_id=strategy_id,
                instrument=signal.instrument, timeframe=signal.timeframe, direction=signal.direction,
                source=signal.source, mode=TriggerMode(strategy.trigger_mode), bar_time=signal.bar_time,
                raw=signal.raw, received_at=now,
            )  # fmt: skip
            row = await tx.insert(event, key)

            if strategy.state not in (StrategyState.PAPER.value, StrategyState.LIVE.value):
                await tx.transition(row, TriggerStatus.BLOCKED, f"strategy_state:{strategy.state}")
                return IngestResult("blocked", row.id, row.status, row.status_reason)

            allow_closed = self._settings.process_when_market_closed or bool(
                cfg.get("process_when_market_closed", False)
            )
            market = self._hours.status(self._calendar(signal.instrument), now)
            if not market.open and not allow_closed:
                await tx.transition(row, TriggerStatus.BLOCKED, f"market_closed:{market.reason}")
                return IngestResult("blocked", row.id, row.status, row.status_reason)

            policy = BudgetPolicy.from_config(
                cfg,
                default_per_hour=self._settings.trigger_default_max_per_hour,
                default_usd_per_day=self._settings.llm_default_max_usd_per_day,
            )
            if (
                plan_reason is not None
            ):  # the plan's daily allowance is spent: same lossless handling as a strategy budget
                decision = BudgetDecision(False, "plan_limit", plan_reason, next_midnight(now))
            else:
                decision = await self._budget.check(tx.session, tenant_id, strategy_id, now, policy)
            if not decision.ok:
                if policy.on_exceed == "queue":
                    release = decision.release_at.isoformat() if decision.release_at else None
                    row.raw = {
                        **row.raw,
                        "_hnyzon": {"release_at": release, "budget": decision.kind},
                    }
                    await tx.transition(row, TriggerStatus.QUEUED, decision.reason)
                    return IngestResult("queued", row.id, row.status, decision.reason)
                row.mode_override = TriggerMode.RULES_ONLY.value
                row.status_reason = f"{decision.reason}; bypassing AI (rules_only, flagged)"
                bypassed = True
            enqueue = TriggerJob(tenant_id, row.id)
            result = IngestResult(
                "accepted", row.id, row.status, row.status_reason, bypassed=bypassed
            )
        await self._queue.enqueue(enqueue)  # only after the row is committed
        return result


def next_release(raw: dict[str, object]) -> datetime | None:
    meta = raw.get("_hnyzon")
    if isinstance(meta, dict) and meta.get("release_at"):
        return datetime.fromisoformat(str(meta["release_at"]))
    return None
