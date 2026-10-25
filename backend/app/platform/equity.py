"""Equity history per broker account: the high-water mark for the drawdown cap (FR-M6-04) and the equity curve (FR-M8).

Snapshots are append-only by convention (never updated). ``peak`` is the maximum equity ever recorded for the account,
including the value being recorded now, so the drawdown cap can never be fooled by a missing history (it degrades to
"drawdown from the current equity" = 0, which is reported as such).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select

from app.core.interfaces import Clock, IdGenerator
from app.core.models import AccountState
from app.platform.db.models import EquitySnapshotRow
from app.platform.db.session import Database


def week_start(now: datetime) -> datetime:
    """Monday 00:00 UTC of the week containing ``now``."""
    base = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return base - timedelta(days=base.weekday())


class EquityStore:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        ids: IdGenerator,
        *,
        min_interval: timedelta = timedelta(seconds=30),
    ) -> None:
        self._db, self._clock, self._ids, self._min_interval = db, clock, ids, min_interval

    async def record(self, tenant_id: uuid.UUID, account: AccountState) -> bool:
        """Store a snapshot unless one was stored for this account within ``min_interval``. Returns True if stored."""
        now = self._clock.now()
        async with self._db.session(tenant_id) as s:
            last = (
                await s.execute(
                    select(func.max(EquitySnapshotRow.ts)).where(
                        EquitySnapshotRow.account_ref == account.account_ref
                    )
                )
            ).scalar_one()
            if last is not None and now - last < self._min_interval:
                return False
            s.add(
                EquitySnapshotRow(
                    id=self._ids.new_id(),
                    tenant_id=tenant_id,
                    account_ref=account.account_ref,
                    venue=account.venue.value,
                    environment=account.environment.value,
                    currency=account.currency,
                    equity=account.equity,
                    balance=account.balance,
                    floating_pnl=account.floating_pnl,
                    realized_today=account.realized_pnl_today,
                    ts=now,
                )
            )
        return True

    async def peak(self, tenant_id: uuid.UUID, account_ref: str, current: Decimal) -> Decimal:
        async with self._db.session(tenant_id) as s:
            stored = (
                await s.execute(
                    select(func.max(EquitySnapshotRow.equity)).where(
                        EquitySnapshotRow.account_ref == account_ref
                    )
                )
            ).scalar_one()
        return max(current, stored) if stored is not None else current

    async def week_start_equity(
        self, tenant_id: uuid.UUID, account_ref: str, fallback: Decimal
    ) -> Decimal:
        """Equity at the first snapshot of this trading week (``fallback`` when the week has no history yet)."""
        start = week_start(self._clock.now())
        async with self._db.session(tenant_id) as s:
            row = (
                await s.execute(
                    select(EquitySnapshotRow.equity)
                    .where(
                        EquitySnapshotRow.account_ref == account_ref, EquitySnapshotRow.ts >= start
                    )
                    .order_by(EquitySnapshotRow.ts)
                    .limit(1)
                )
            ).scalar_one_or_none()
        return row if row is not None else fallback
