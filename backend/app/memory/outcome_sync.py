"""Outcome sync (FR-M8-02): make sure EVERY closed position has an Outcome, whoever closed it.

The reconciler writes outcomes for positions that left the venue on their own (stop/target). Positions the platform closed
itself - kill switch, manual close, square-off, trade-management partial exits - are closed in the database without a price.
This idempotent job asks the venue's history for how they really ended (price, gross P&L, fees, MAE/MFE where known) and
records the outcome, then copies outcomes onto the stored trade summaries. Running it twice changes nothing.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select

from app.brokers.history import HistorySource
from app.brokers.registry import BrokerRegistry
from app.core.logging import get_logger
from app.execution.outcomes import MissingRiskError, OutcomeRecorder
from app.memory.recall import sync_outcomes
from app.platform.db.models import OutcomeRow, PositionRecord
from app.platform.db.session import Database

log = get_logger(__name__)


@dataclass(frozen=True)
class SyncReport:
    recorded: int = 0
    no_history: int = 0
    no_risk_amount: int = 0
    memory_updated: int = 0


class OutcomeSync:
    def __init__(self, db: Database, registry: BrokerRegistry, outcomes: OutcomeRecorder) -> None:
        self._db, self._registry, self._outcomes = db, registry, outcomes

    async def run_once(self, tenant_id: uuid.UUID) -> SyncReport:
        async with self._db.session(tenant_id) as s:
            closed = (
                (await s.execute(select(PositionRecord).where(PositionRecord.status == "closed")))
                .scalars()
                .all()
            )
            have = {row[0] for row in (await s.execute(select(OutcomeRow.decision_id))).all()}
        by_venue = {h.venue.value: h for h in self._registry.all()}
        recorded = no_history = no_risk = 0
        for rec in closed:
            if rec.decision_id in have or rec.venue_position_id is None:
                continue
            handle = by_venue.get(rec.venue)
            if handle is None or not isinstance(handle.broker, HistorySource):
                no_history += 1
                continue
            try:
                info = await handle.broker.close_info(rec.venue_position_id, rec.opened_at)
            except Exception as exc:
                log.warning(
                    "outcome_history_failed",
                    position=rec.venue_position_id,
                    exc_type=type(exc).__name__,
                )
                no_history += 1
                continue
            if info is None:
                no_history += 1
                continue
            try:
                await self._outcomes.record(tenant_id, rec, info)
            except MissingRiskError:
                no_risk += 1
                continue
            recorded += 1
        return SyncReport(recorded, no_history, no_risk, await sync_outcomes(self._db, tenant_id))
