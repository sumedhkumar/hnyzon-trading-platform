"""Reconciler (FR-M7-08): compare venue state with the database, resolve what can be resolved, alert on drift.

READ-ONLY toward brokers (it never calls an order method; adopting an unknown order goes through
``Executor.reconcile_order``). Mismatch classes:

* ``closed_at_venue``   position gone but it carried SL/TP: normal bracket exit -> close record + Outcome (info)
* ``missing_at_venue``  position gone with no stops to explain it -> ALERT, close record flagged
* ``orphan_at_venue``   a system-tagged venue position we have no record of -> ALERT + PAUSE the strategy
* ``qty_mismatch`` / ``stops_mismatch`` -> ALERT (+ pause when quantity drifted); internal record is corrected
* ``broker_unreachable`` -> ALERT (no pause: we simply cannot see)
* ``order_unresolved``  an UNKNOWN order the venue could not confirm yet
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select

from app.brokers.history import CloseInfo, HistorySource
from app.brokers.registry import BrokerHandle, BrokerRegistry
from app.core.interfaces import Clock
from app.core.logging import get_logger
from app.core.models import Position
from app.core.tags import is_system_tag, tag_matches_strategy
from app.execution.executor import Executor
from app.execution.outcomes import MissingRiskError, OutcomeRecorder
from app.execution.store import ExecutionStore
from app.platform.db.models import PositionRecord, Strategy

log = get_logger(__name__)
Alert = Callable[["Mismatch"], Awaitable[None]]
Pause = Callable[[uuid.UUID, uuid.UUID | None, str], Awaitable[None]]


@dataclass(frozen=True)
class Mismatch:
    kind: str
    detail: str
    severity: str  # info | alert
    broker_key: str
    venue_position_id: str | None = None
    strategy_id: uuid.UUID | None = None


@dataclass
class ReconcileReport:
    checked_at: datetime
    mismatches: list[Mismatch] = field(default_factory=list)
    orders_resolved: int = 0
    positions_closed: int = 0
    paused: list[uuid.UUID] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not any(m.severity == "alert" for m in self.mismatches)


class Reconciler:
    def __init__(
        self,
        store: ExecutionStore,
        registry: BrokerRegistry,
        executor: Executor,
        outcomes: OutcomeRecorder,
        clock: Clock,
        *,
        alert: Alert | None = None,
        pause: Pause | None = None,
    ) -> None:
        self._store, self._registry, self._executor, self._outcomes, self._clock = (
            store,
            registry,
            executor,
            outcomes,
            clock,
        )
        self._alert, self._pause = alert, pause

    async def run_once(self, tenant_id: uuid.UUID) -> ReconcileReport:
        report = ReconcileReport(checked_at=self._clock.now())
        for handle in self._registry.all():
            try:
                venue_positions = list(await handle.broker.positions())
                await handle.broker.orders()
            except Exception as exc:
                report.mismatches.append(
                    Mismatch(
                        "broker_unreachable",
                        f"{handle.key}: {type(exc).__name__}",
                        "alert",
                        handle.key,
                    )
                )
                continue
            await self._orders(tenant_id, handle, report)
            await self._positions(tenant_id, handle, venue_positions, report)
        for m in report.mismatches:
            if m.severity == "alert" and self._alert is not None:
                await self._alert(m)
        return report

    async def _orders(
        self, tenant_id: uuid.UUID, handle: BrokerHandle, report: ReconcileReport
    ) -> None:
        for stored in await self._store.open_orders(tenant_id):
            intent = await self._store.get_intent(tenant_id, stored.intent_id)
            if intent is None or intent.venue is not handle.venue:
                continue
            try:
                result = await self._executor.reconcile_order(
                    tenant_id, handle.key, stored.intent_id
                )
            except Exception as exc:
                report.mismatches.append(
                    Mismatch(
                        "order_unresolved",
                        f"{stored.order_id}: {type(exc).__name__}",
                        "alert",
                        handle.key,
                        strategy_id=intent.strategy_id,
                    )
                )
                continue
            if result.status == "unknown_pending":
                # in flight or not visible yet: informational (an UNKNOWN order never lands here, a
                # negative lookup rejects it - see Executor.reconcile_order)
                report.mismatches.append(
                    Mismatch(
                        "order_unresolved",
                        f"order {stored.order_id} ({stored.state.value}) not visible at the venue yet",
                        "info",
                        handle.key,
                        strategy_id=intent.strategy_id,
                    )
                )
            else:
                report.orders_resolved += 1

    async def _positions(
        self,
        tenant_id: uuid.UUID,
        handle: BrokerHandle,
        venue_positions: list[Position],
        report: ReconcileReport,
    ) -> None:
        everything = {p.id: p for p in venue_positions}
        mine = {p.id: p for p in venue_positions if any(is_system_tag(t) for t in p.tags)}
        internal = {
            r.venue_position_id: r
            for r in await self._store.open_positions(tenant_id, handle.venue.value)
            if r.venue_position_id
        }
        for pid, rec in internal.items():
            venue = everything.get(
                pid
            )  # a tag lost by the venue (old CNC day) must not look like a close
            if venue is None:
                await self._gone(tenant_id, handle, rec, report)
                continue
            if venue.qty != rec.qty:
                report.mismatches.append(
                    Mismatch(
                        "qty_mismatch",
                        f"{pid}: venue {venue.qty} vs recorded {rec.qty}",
                        "alert",
                        handle.key,
                        pid,
                        rec.strategy_id,
                    )
                )
                await self._store.update_position(tenant_id, rec.id, qty=venue.qty)
                await self._do_pause(tenant_id, rec.strategy_id, f"quantity drift on {pid}", report)
            if (venue.sl, venue.tp) != (rec.sl, rec.tp):
                report.mismatches.append(
                    Mismatch(
                        "stops_mismatch",
                        f"{pid}: venue sl/tp {venue.sl}/{venue.tp} vs recorded {rec.sl}/{rec.tp}",
                        "alert",
                        handle.key,
                        pid,
                        rec.strategy_id,
                    )
                )
                await self._store.update_position(tenant_id, rec.id, sl=venue.sl, tp=venue.tp)
        for pid, venue in mine.items():
            if pid not in internal:
                strategy = await self._strategy_for_tags(tenant_id, venue.tags)
                report.mismatches.append(
                    Mismatch(
                        "orphan_at_venue",
                        f"system-tagged position {pid} has no internal record",
                        "alert",
                        handle.key,
                        pid,
                        strategy,
                    )
                )
                await self._do_pause(tenant_id, strategy, f"orphan position {pid}", report)

    async def _gone(
        self,
        tenant_id: uuid.UUID,
        handle: BrokerHandle,
        rec: PositionRecord,
        report: ReconcileReport,
    ) -> None:
        pid = rec.venue_position_id or "?"
        info: CloseInfo | None = None
        if isinstance(handle.broker, HistorySource):
            info = await handle.broker.close_info(pid, rec.opened_at)
        explained = rec.sl is not None or rec.tp is not None
        kind, severity = (
            ("closed_at_venue", "info") if explained or info else ("missing_at_venue", "alert")
        )
        report.mismatches.append(
            Mismatch(
                kind,
                f"{pid} is no longer open at the venue" + (f" ({info.reason})" if info else ""),
                severity,
                handle.key,
                pid,
                rec.strategy_id,
            )
        )
        closed = await self._store.close_position(
            tenant_id, rec.id, price=info.price if info else None, reason=info.reason if info else kind,
            pnl=info.pnl if info else None, fees=info.fees if info else None, mae=info.mae if info else None, mfe=info.mfe if info else None,
        )  # fmt: skip
        report.positions_closed += 1
        if info is not None:
            try:
                await self._outcomes.record(tenant_id, closed, info)
            except MissingRiskError:
                log.warning("outcome_skipped_no_risk", position=str(rec.id))

    async def _strategy_for_tags(
        self, tenant_id: uuid.UUID, tags: tuple[str, ...]
    ) -> uuid.UUID | None:
        """Tags carry only an 8-hex strategy prefix; resolve it against this tenant's strategies."""
        async with self._store.db.session(tenant_id) as s:
            for sid in (await s.execute(select(Strategy.id))).scalars():
                if any(tag_matches_strategy(t, sid) for t in tags):
                    return sid
        return None

    async def _do_pause(
        self,
        tenant_id: uuid.UUID,
        strategy_id: uuid.UUID | None,
        reason: str,
        report: ReconcileReport,
    ) -> None:
        if self._pause is not None and strategy_id is not None and strategy_id not in report.paused:
            await self._pause(tenant_id, strategy_id, reason)
            report.paused.append(strategy_id)
