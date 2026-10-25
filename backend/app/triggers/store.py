"""Trigger persistence + the validated status machine (FR-M2-09).

received -> queued | processing | deduped | blocked
queued   -> processing | deduped | blocked
processing -> judged | blocked
judged   -> executed | blocked
(deduped, blocked, executed are terminal)

Every change appends a ``trigger_status_history`` row (the audit trail and SSE resume source) and,
after the transaction commits, is published on the event bus.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import Side, TriggerMode, TriggerSource, TriggerStatus
from app.core.errors import HnyzonError
from app.core.interfaces import Clock, IdGenerator
from app.core.models import TriggerEvent
from app.platform.db.models import TriggerEventRow, TriggerStatusHistory
from app.platform.db.session import Database
from app.triggers.bus import EventBus, StatusEvent

S = TriggerStatus
TRANSITIONS: dict[TriggerStatus | None, frozenset[TriggerStatus]] = {
    None: frozenset({S.RECEIVED}),
    S.RECEIVED: frozenset({S.QUEUED, S.PROCESSING, S.DEDUPED, S.BLOCKED}),
    S.QUEUED: frozenset({S.PROCESSING, S.DEDUPED, S.BLOCKED}),
    S.PROCESSING: frozenset({S.JUDGED, S.BLOCKED}),
    S.JUDGED: frozenset({S.EXECUTED, S.BLOCKED}),
    S.DEDUPED: frozenset(),
    S.BLOCKED: frozenset(),
    S.EXECUTED: frozenset(),
}
TERMINAL = frozenset(s for s, nxt in TRANSITIONS.items() if s is not None and not nxt)


class InvalidTransitionError(HnyzonError):
    code = "invalid_transition"


def effective_mode(row: TriggerEventRow) -> TriggerMode:
    """The mode that governs execution: a budget bypass downgrades ai_filter to rules_only."""
    return TriggerMode(row.mode_override or row.mode)


def row_to_event(row: TriggerEventRow) -> TriggerEvent:
    return TriggerEvent(
        id=row.id, tenant_id=row.tenant_id, strategy_id=row.strategy_id, instrument=row.instrument,
        timeframe=row.timeframe, direction=Side(row.direction) if row.direction else None,
        source=TriggerSource(row.source), mode=TriggerMode(row.mode), bar_time=row.bar_time,
        raw=dict(row.raw or {}), received_at=row.received_at,
    )  # fmt: skip


class TriggerTx:
    def __init__(self, store: TriggerStore, session: AsyncSession, tenant_id: uuid.UUID,
                 pending: list[StatusEvent]) -> None:  # fmt: skip
        self.session = session
        self.tenant_id = tenant_id
        self._store = store
        self._pending = pending

    async def insert(
        self, event: TriggerEvent, dedupe: str, *, reason: str | None = None
    ) -> TriggerEventRow:
        now = self._store.clock.now()
        row = TriggerEventRow(
            id=event.id, tenant_id=event.tenant_id, strategy_id=event.strategy_id,
            instrument=event.instrument, timeframe=event.timeframe,
            direction=event.direction.value if event.direction else None,
            source=event.source.value, mode=event.mode.value, status=S.RECEIVED.value,
            dedupe_key=dedupe, bar_time=event.bar_time, raw=event.raw, received_at=event.received_at,
            duplicate_count=0, status_reason=reason, updated_at=now,
        )  # fmt: skip
        self.session.add(row)
        await self.session.flush()
        self._record(row, None, S.RECEIVED, reason, seq=1, ts=now)
        await self.session.flush()
        return row

    async def by_id(self, trigger_id: uuid.UUID) -> TriggerEventRow | None:
        return (
            await self.session.execute(
                select(TriggerEventRow).where(TriggerEventRow.id == trigger_id)
            )
        ).scalar_one_or_none()

    async def by_dedupe(self, key: str) -> TriggerEventRow | None:
        return (
            await self.session.execute(
                select(TriggerEventRow).where(TriggerEventRow.dedupe_key == key)
            )
        ).scalar_one_or_none()

    async def bump_duplicate(self, row: TriggerEventRow) -> int:
        await self.session.execute(
            update(TriggerEventRow)
            .where(TriggerEventRow.id == row.id)
            .values(
                duplicate_count=TriggerEventRow.duplicate_count + 1,
                updated_at=self._store.clock.now(),
            )
        )
        await self.session.refresh(row)
        return int(row.duplicate_count)

    async def transition(
        self, row: TriggerEventRow, to: TriggerStatus, reason: str | None = None, **updates: Any
    ) -> StatusEvent:
        current = TriggerStatus(row.status)
        if to not in TRANSITIONS[current]:
            raise InvalidTransitionError(
                f"trigger {row.id}: {current.value} -> {to.value} is not allowed",
                missing_input=f"transition:{current.value}->{to.value}",
            )
        now = self._store.clock.now()
        seq = (
            int(
                (
                    await self.session.execute(
                        select(func.max(TriggerStatusHistory.seq)).where(
                            TriggerStatusHistory.trigger_id == row.id
                        )
                    )
                ).scalar_one()
                or 0
            )
            + 1
        )
        row.status = to.value
        row.status_reason = reason
        row.updated_at = now
        if to is S.QUEUED:
            row.queued_at = now
        for name, value in updates.items():
            setattr(row, name, value)
        event = self._record(row, current, to, reason, seq=seq, ts=now)
        await self.session.flush()
        return event

    def _record(
        self, row: TriggerEventRow, frm: TriggerStatus | None, to: TriggerStatus, reason: str | None,
        *, seq: int, ts: datetime,
    ) -> StatusEvent:  # fmt: skip
        history_id = self._store.ids.new_id()
        self.session.add(
            TriggerStatusHistory(
                id=history_id, tenant_id=row.tenant_id, trigger_id=row.id, seq=seq,
                from_status=frm.value if frm else None, to_status=to.value, reason=reason, ts=ts,
            )
        )  # fmt: skip
        event = StatusEvent(
            tenant_id=row.tenant_id, trigger_id=row.id, history_id=history_id, seq=seq,
            from_status=frm.value if frm else None, to_status=to.value, reason=reason, ts=ts,
            instrument=row.instrument, strategy_id=row.strategy_id,
        )  # fmt: skip
        self._pending.append(event)
        return event


class TriggerStore:
    def __init__(self, db: Database, clock: Clock, ids: IdGenerator, bus: EventBus) -> None:
        self.db = db
        self.clock = clock
        self.ids = ids
        self.bus = bus

    @asynccontextmanager
    async def tx(self, tenant_id: uuid.UUID) -> AsyncIterator[TriggerTx]:
        pending: list[StatusEvent] = []
        async with self.db.session(tenant_id) as session:
            yield TriggerTx(self, session, tenant_id, pending)
        for event in pending:  # only after a successful commit
            await self.bus.publish(event)
