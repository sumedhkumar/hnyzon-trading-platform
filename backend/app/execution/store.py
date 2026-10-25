"""Persistence for the execution path: intents, order headers, lifecycle events, fills, positions.

Everything on the order path is append-only except ``position_record`` (open/closed state) - an order's
history can be replayed from ``order_event`` rows and never edited (ADR 0004).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.enums import OrderState, Side
from app.core.interfaces import Clock, IdGenerator
from app.core.models import Order, OrderIntent
from app.execution.lifecycle import OPEN, check_transition
from app.platform.db.models import (
    FillRow,
    OrderEvent,
    OrderIntentRow,
    OrderRow,
    PositionRecord,
)
from app.platform.db.session import Database


@dataclass(frozen=True)
class StoredOrder:
    intent_id: uuid.UUID
    order_id: uuid.UUID
    state: OrderState
    filled_qty: Decimal
    venue_order_id: str | None
    reject_reason: str | None


class ExecutionStore:
    def __init__(self, db: Database, clock: Clock, ids: IdGenerator) -> None:
        self.db, self.clock, self.ids = db, clock, ids

    # ---- intents / headers ----------------------------------------------------------------------
    async def create_intent(self, intent: OrderIntent) -> bool:
        """Insert the intent + order header + CREATED event. False => this idempotency key already exists."""
        now = self.clock.now()
        try:
            async with self.db.session(intent.tenant_id) as s:
                s.add(
                    OrderIntentRow(
                        id=intent.id,
                        tenant_id=intent.tenant_id,
                        strategy_id=intent.strategy_id,
                        decision_id=intent.decision_id,
                        idempotency_key=intent.idempotency_key,
                        instrument=intent.instrument,
                        venue=intent.venue.value,
                        environment=intent.environment.value,
                        side=intent.side.value,
                        qty=intent.qty,
                        sl=intent.sl,
                        tp=intent.tp,
                        tags=list(intent.tags),
                        created_at=now,
                    )
                )
                await s.flush()
                s.add(
                    OrderRow(
                        id=intent.id,
                        tenant_id=intent.tenant_id,
                        intent_id=intent.id,
                        instrument=intent.instrument,
                        side=intent.side.value,
                        qty=intent.qty,
                        created_at=now,
                    )
                )
                await s.flush()
                s.add(
                    OrderEvent(
                        id=self.ids.new_id(),
                        tenant_id=intent.tenant_id,
                        order_id=intent.id,
                        seq=1,
                        state=OrderState.CREATED.value,
                        created_at=now,
                    )
                )
        except IntegrityError:
            return False
        return True

    async def intent_by_key(self, tenant_id: uuid.UUID, key: str) -> OrderIntent | None:
        async with self.db.session(tenant_id) as s:
            row = (
                await s.execute(select(OrderIntentRow).where(OrderIntentRow.idempotency_key == key))
            ).scalar_one_or_none()
            return None if row is None else _intent(row)

    async def get_intent(self, tenant_id: uuid.UUID, intent_id: uuid.UUID) -> OrderIntent | None:
        async with self.db.session(tenant_id) as s:
            row = (
                await s.execute(select(OrderIntentRow).where(OrderIntentRow.id == intent_id))
            ).scalar_one_or_none()
            return None if row is None else _intent(row)

    # ---- lifecycle ------------------------------------------------------------------------------
    async def _latest(self, s: AsyncSession, order_id: uuid.UUID) -> OrderEvent | None:
        return (
            await s.execute(
                select(OrderEvent)
                .where(OrderEvent.order_id == order_id)
                .order_by(OrderEvent.seq.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

    async def record_state(
        self, tenant_id: uuid.UUID, order_id: uuid.UUID, state: OrderState, *, venue_order_id: str | None = None,
        filled_qty: Decimal = Decimal(0), reject_reason: str | None = None,
    ) -> StoredOrder:  # fmt: skip
        """Append the next lifecycle event, validating the transition. Carries forward the venue order id."""
        async with self.db.session(tenant_id) as s:
            last = await self._latest(s, order_id)
            current = OrderState(last.state) if last else None
            check_transition(current, state)
            seq = (last.seq if last else 0) + 1
            carried = venue_order_id or (last.venue_order_id if last else None)
            s.add(
                OrderEvent(
                    id=self.ids.new_id(),
                    tenant_id=tenant_id,
                    order_id=order_id,
                    seq=seq,
                    state=state.value,
                    venue_order_id=carried,
                    filled_qty=filled_qty,
                    reject_reason=reject_reason,
                    created_at=self.clock.now(),
                )
            )
            intent_id = (
                await s.execute(select(OrderRow.intent_id).where(OrderRow.id == order_id))
            ).scalar_one()
        return StoredOrder(intent_id, order_id, state, filled_qty, carried, reject_reason)

    async def current(self, tenant_id: uuid.UUID, order_id: uuid.UUID) -> StoredOrder | None:
        async with self.db.session(tenant_id) as s:
            last = await self._latest(s, order_id)
            if last is None:
                return None
            intent_id = (
                await s.execute(select(OrderRow.intent_id).where(OrderRow.id == order_id))
            ).scalar_one()
            return StoredOrder(
                intent_id,
                order_id,
                OrderState(last.state),
                last.filled_qty,
                last.venue_order_id,
                last.reject_reason,
            )

    async def open_orders(self, tenant_id: uuid.UUID) -> list[StoredOrder]:
        """Orders whose latest state is non-terminal (the reconciler's worklist)."""
        async with self.db.session(tenant_id) as s:
            latest = (
                select(OrderEvent.order_id, func.max(OrderEvent.seq).label("seq"))
                .group_by(OrderEvent.order_id)
                .subquery()
            )
            rows = (
                await s.execute(
                    select(OrderEvent, OrderRow.intent_id)
                    .join(
                        latest,
                        (OrderEvent.order_id == latest.c.order_id)
                        & (OrderEvent.seq == latest.c.seq),
                    )
                    .join(OrderRow, OrderRow.id == OrderEvent.order_id)
                )
            ).all()
            return [
                StoredOrder(
                    iid,
                    ev.order_id,
                    OrderState(ev.state),
                    ev.filled_qty,
                    ev.venue_order_id,
                    ev.reject_reason,
                )
                for ev, iid in rows
                if OrderState(ev.state) in OPEN
            ]

    async def record_fill(
        self,
        tenant_id: uuid.UUID,
        order_id: uuid.UUID,
        price: Decimal,
        qty: Decimal,
        fee: Decimal,
        at: datetime,
    ) -> None:
        async with self.db.session(tenant_id) as s:
            s.add(
                FillRow(
                    id=self.ids.new_id(),
                    tenant_id=tenant_id,
                    order_id=order_id,
                    price=price,
                    qty=qty,
                    fee=fee,
                    time=at,
                )
            )

    async def fills_total(self, tenant_id: uuid.UUID, order_id: uuid.UUID) -> Decimal:
        async with self.db.session(tenant_id) as s:
            rows = (
                (await s.execute(select(FillRow.qty).where(FillRow.order_id == order_id)))
                .scalars()
                .all()
            )
            return sum(rows, Decimal(0))

    # ---- positions ------------------------------------------------------------------------------
    async def open_position(
        self, order: Order, intent: OrderIntent, *, tag: str, risk_amount: Decimal | None, entry_price: Decimal | None = None,
    ) -> PositionRecord:  # fmt: skip
        now = self.clock.now()
        async with self.db.session(intent.tenant_id) as s:
            existing = (
                await s.execute(select(PositionRecord).where(PositionRecord.intent_id == intent.id))
            ).scalar_one_or_none()
            if existing is not None:
                existing.qty, existing.updated_at = order.filled_qty, now
                return existing
            rec = PositionRecord(
                id=self.ids.new_id(), tenant_id=intent.tenant_id, strategy_id=intent.strategy_id,
                decision_id=intent.decision_id, intent_id=intent.id, instrument=intent.instrument,
                venue=intent.venue.value, environment=intent.environment.value, side=intent.side.value,
                qty=order.filled_qty, entry_price=entry_price or order.avg_fill_price or Decimal(0), sl=intent.sl,
                tp=intent.tp, venue_position_id=order.position_id, tag=tag, risk_amount=risk_amount,
                status="open", opened_at=now, updated_at=now,
            )  # fmt: skip
            s.add(rec)
            await s.flush()
            return rec

    async def open_positions(
        self, tenant_id: uuid.UUID, venue: str | None = None
    ) -> list[PositionRecord]:
        async with self.db.session(tenant_id) as s:
            q = select(PositionRecord).where(PositionRecord.status == "open")
            if venue:
                q = q.where(PositionRecord.venue == venue)
            return list((await s.execute(q.order_by(PositionRecord.opened_at))).scalars())

    async def update_position(
        self, tenant_id: uuid.UUID, record_id: uuid.UUID, **fields: object
    ) -> None:
        async with self.db.session(tenant_id) as s:
            rec = (
                await s.execute(select(PositionRecord).where(PositionRecord.id == record_id))
            ).scalar_one()
            for k, v in fields.items():
                setattr(rec, k, v)
            rec.updated_at = self.clock.now()

    async def close_position(
        self, tenant_id: uuid.UUID, record_id: uuid.UUID, *, price: Decimal | None, reason: str, pnl: Decimal | None,
        fees: Decimal | None = None, mae: Decimal | None = None, mfe: Decimal | None = None,
    ) -> PositionRecord:  # fmt: skip
        now = self.clock.now()
        async with self.db.session(tenant_id) as s:
            rec = (
                await s.execute(select(PositionRecord).where(PositionRecord.id == record_id))
            ).scalar_one()
            rec.status, rec.closed_at, rec.close_price, rec.close_reason = (
                "closed",
                now,
                price,
                reason,
            )
            rec.realized_pnl, rec.fees, rec.mae, rec.mfe, rec.updated_at = pnl, fees, mae, mfe, now
            await s.flush()
            return rec


def _intent(row: OrderIntentRow) -> OrderIntent:
    from app.core.enums import Environment, Venue

    return OrderIntent(
        id=row.id, tenant_id=row.tenant_id, strategy_id=row.strategy_id, decision_id=row.decision_id,
        idempotency_key=row.idempotency_key, instrument=row.instrument, venue=Venue(row.venue),
        environment=Environment(row.environment), side=Side(row.side), qty=row.qty, sl=row.sl, tp=row.tp,
        tags=tuple(row.tags or ()),
    )  # fmt: skip
