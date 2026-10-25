"""Close detection -> Outcome rows (feeds Module 6 analytics/calibration; FR-M8-02 hook).

R-multiple = net P&L / money risked at the stop. Without a recorded risk amount the outcome is still stored
(pnl, result) but the R-multiple is marked unknown by raising ``MissingRiskError`` to the caller instead of
inventing a number.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import select

from app.brokers.history import CloseInfo, HistorySource
from app.core.enums import OutcomeResult
from app.core.errors import HnyzonError
from app.core.interfaces import Clock, IdGenerator
from app.platform.db.models import OutcomeRow, PositionRecord
from app.platform.db.session import Database

BREAKEVEN_R = Decimal("0.05")
__all__ = [
    "BREAKEVEN_R",
    "CloseInfo",
    "HistorySource",
    "MissingRiskError",
    "OutcomeRecorder",
    "classify",
]


class MissingRiskError(HnyzonError):
    code = "missing_risk_amount"


def classify(r_multiple: Decimal) -> OutcomeResult:
    if abs(r_multiple) < BREAKEVEN_R:
        return OutcomeResult.BREAKEVEN
    return OutcomeResult.WIN if r_multiple > 0 else OutcomeResult.LOSS


class OutcomeRecorder:
    def __init__(self, db: Database, clock: Clock, ids: IdGenerator) -> None:
        self._db, self._clock, self._ids = db, clock, ids

    async def record(
        self, tenant_id: uuid.UUID, rec: PositionRecord, info: CloseInfo
    ) -> OutcomeRow:
        """Idempotent per decision: a second call returns the stored outcome."""
        if rec.risk_amount is None or rec.risk_amount <= 0:
            raise MissingRiskError(
                f"position {rec.id} has no risk amount; R-multiple unknown",
                missing_input="risk_amount",
            )
        net = info.pnl - info.fees
        r = net / rec.risk_amount
        async with self._db.session(tenant_id) as s:
            existing = (
                await s.execute(select(OutcomeRow).where(OutcomeRow.decision_id == rec.decision_id))
            ).scalar_one_or_none()
            if existing is not None:
                return existing
            row = OutcomeRow(
                id=self._ids.new_id(), tenant_id=tenant_id, decision_id=rec.decision_id, result=classify(r).value,
                r_multiple=r.quantize(Decimal("0.0001")), pnl=net, mae=info.mae, mfe=info.mfe, fees=info.fees,
                closed_at=info.closed_at,
            )  # fmt: skip
            s.add(row)
            await s.flush()
            return row
