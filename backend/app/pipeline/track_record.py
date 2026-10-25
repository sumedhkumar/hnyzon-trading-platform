"""The strategy's measured recent record (FR-M3-06) and loss streak, from closed outcomes. Numbers only."""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import select

from app.agents.context import TrackRecord
from app.core.enums import OutcomeResult
from app.platform.db.models import BaselineResultRow, DecisionRow, OutcomeRow
from app.platform.db.session import Database

ZERO = Decimal(0)


class DbTrackRecord:
    def __init__(self, db: Database, window: int = 30) -> None:
        self._db, self._window = db, window

    async def _recent(
        self, tenant_id: uuid.UUID, strategy_id: uuid.UUID
    ) -> list[tuple[OutcomeRow, bool, Decimal | None]]:
        async with self._db.session(tenant_id) as s:
            rows = (
                await s.execute(
                    select(OutcomeRow, DecisionRow.ai_reviewed, BaselineResultRow.r_multiple)
                    .join(DecisionRow, DecisionRow.id == OutcomeRow.decision_id)
                    .outerjoin(
                        BaselineResultRow, BaselineResultRow.decision_id == OutcomeRow.decision_id
                    )
                    .where(DecisionRow.strategy_id == strategy_id)
                    .order_by(OutcomeRow.closed_at.desc())
                    .limit(self._window)
                )
            ).all()
            return [(o, bool(ai), base) for o, ai, base in rows]

    async def get(self, tenant_id: uuid.UUID, strategy_id: uuid.UUID) -> TrackRecord:
        rows = await self._recent(tenant_id, strategy_id)
        wins = sum(1 for o, _, _ in rows if o.result == OutcomeResult.WIN.value)
        losses = sum(1 for o, _, _ in rows if o.result == OutcomeResult.LOSS.value)
        avg = sum((o.r_multiple for o, _, _ in rows), ZERO) / len(rows) if rows else None
        baselines = [b for _, _, b in rows if b is not None]
        return TrackRecord(
            trades=len(rows), wins=wins, losses=losses, avg_r=avg, ai_reviewed_trades=sum(1 for _, ai, _ in rows if ai),
            baseline_avg_r=(sum(baselines, ZERO) / len(baselines)) if baselines else None,
            window=f"last {self._window} closed trades",
        )  # fmt: skip

    async def loss_streak(self, tenant_id: uuid.UUID, strategy_id: uuid.UUID) -> int:
        streak = 0
        for outcome, _, _ in await self._recent(tenant_id, strategy_id):
            if outcome.result != OutcomeResult.LOSS.value:
                break
            streak += 1
        return streak
