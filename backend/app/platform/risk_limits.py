"""Persistence for risk limits with cooling-off, audit-logged (FR-M6-14, FR-M11-07).

The pure policy lives in ``app.risk.limits_policy``; this repository only stores the record and writes one
audit entry per field decision (applied / scheduled / cancelled_pending). ``scope`` is ``"tenant"`` (defaults
for every strategy) or a strategy id (override). ``effective_for`` returns the strategy override if one exists.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select

from app.core.interfaces import Clock, IdGenerator
from app.platform import audit
from app.platform.db.models import RiskLimitsRow
from app.platform.db.session import Database
from app.risk.limits import RiskLimits
from app.risk.limits_policy import ChangeEvent, LimitsRecord, propose, resolve

TENANT_SCOPE = "tenant"


class RiskLimitsRepository:
    def __init__(self, db: Database, clock: Clock, ids: IdGenerator) -> None:
        self._db, self._clock, self._ids = db, clock, ids

    async def _load(self, tenant_id: uuid.UUID, scope: str) -> LimitsRecord | None:
        async with self._db.session(tenant_id) as s:
            row = (
                await s.execute(select(RiskLimitsRow).where(RiskLimitsRow.scope == scope))
            ).scalar_one_or_none()
            return None if row is None else LimitsRecord.model_validate(row.record)

    async def _save(
        self, tenant_id: uuid.UUID, scope: str, record: LimitsRecord, now: datetime
    ) -> None:
        payload = record.model_dump(mode="json")
        async with self._db.session(tenant_id) as s:
            row = (
                await s.execute(select(RiskLimitsRow).where(RiskLimitsRow.scope == scope))
            ).scalar_one_or_none()
            if row is None:
                s.add(
                    RiskLimitsRow(
                        id=self._ids.new_id(), tenant_id=tenant_id, scope=scope, record=payload,
                        updated_at=now,
                    )
                )  # fmt: skip
            else:
                row.record, row.updated_at = payload, now

    async def get(self, tenant_id: uuid.UUID, scope: str = TENANT_SCOPE) -> LimitsRecord:
        """Current record with any due loosening promoted (and persisted)."""
        now = self._clock.now()
        stored = await self._load(tenant_id, scope)
        resolved = resolve(stored if stored is not None else LimitsRecord(), now)
        if stored is not None and resolved != stored:
            await self._save(tenant_id, scope, resolved, now)
            await audit.append(
                self._db, tenant_id, self._clock, self._ids, actor="system",
                action="risk_limits.cooling_off_elapsed", target=scope,
                after=resolved.effective.model_dump(mode="json"),
            )  # fmt: skip
        return resolved

    async def has_record(self, tenant_id: uuid.UUID, scope: str = TENANT_SCOPE) -> bool:
        return await self._load(tenant_id, scope) is not None

    async def initialise(
        self, tenant_id: uuid.UUID, limits: RiskLimits, *, actor: str, scope: str = TENANT_SCOPE
    ) -> LimitsRecord:
        """First-time setup: there is nothing yet to protect, so no cooling-off. Refused once a record exists."""
        if await self.has_record(tenant_id, scope):
            raise ValueError(
                "limits already exist; use propose() so the cooling-off policy applies"
            )
        record = LimitsRecord(effective=limits)
        await self._save(tenant_id, scope, record, self._clock.now())
        await audit.append(
            self._db, tenant_id, self._clock, self._ids, actor=actor, action="risk_limits.initial_setup", target=scope,
            after=limits.model_dump(mode="json"),
        )  # fmt: skip
        return record

    async def effective(self, tenant_id: uuid.UUID, scope: str = TENANT_SCOPE) -> RiskLimits:
        return (await self.get(tenant_id, scope)).effective

    async def effective_for(self, tenant_id: uuid.UUID, strategy_id: uuid.UUID) -> RiskLimits:
        if await self._load(tenant_id, str(strategy_id)) is not None:
            return await self.effective(tenant_id, str(strategy_id))
        return await self.effective(tenant_id, TENANT_SCOPE)

    async def propose(
        self, tenant_id: uuid.UUID, proposed: RiskLimits, *, actor: str, scope: str = TENANT_SCOPE
    ) -> tuple[LimitsRecord, tuple[ChangeEvent, ...]]:
        now = self._clock.now()
        record = await self.get(tenant_id, scope)
        new_record, events = propose(record, proposed, actor=actor, now=now)
        if events:
            await self._save(tenant_id, scope, new_record, now)
            for ev in events:
                await audit.append(
                    self._db, tenant_id, self._clock, self._ids, actor=actor,
                    action=f"risk_limits.{ev.decision}", target=f"{scope}:{ev.field}",
                    before=ev.old, after=ev.new,
                )  # fmt: skip
        return new_record, events
