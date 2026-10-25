"""Persisted kill-switch state per scope ('tenant' or a strategy id), audit-logged (FR-M6-13, FR-M11-07)."""

from __future__ import annotations

import uuid

from sqlalchemy import select

from app.core.interfaces import Clock, IdGenerator
from app.platform import audit
from app.platform.db.models import KillSwitchRow
from app.platform.db.session import Database
from app.risk.killswitch import KillSwitchState, engage, release

TENANT_SCOPE = "tenant"


class KillSwitchStore:
    def __init__(self, db: Database, clock: Clock, ids: IdGenerator) -> None:
        self._db, self._clock, self._ids = db, clock, ids

    async def get(self, tenant_id: uuid.UUID, scope: str = TENANT_SCOPE) -> KillSwitchState:
        async with self._db.session(tenant_id) as s:
            row = (
                await s.execute(select(KillSwitchRow).where(KillSwitchRow.scope == scope))
            ).scalar_one_or_none()
            return KillSwitchState() if row is None else KillSwitchState.model_validate(row.state)

    async def effective(
        self, tenant_id: uuid.UUID, strategy_id: uuid.UUID | None = None
    ) -> KillSwitchState:
        """The switch that applies to a strategy: tenant-wide first, then the strategy's own."""
        tenant = await self.get(tenant_id)
        if tenant.engaged or strategy_id is None:
            return tenant
        return await self.get(tenant_id, str(strategy_id))

    async def _save(self, tenant_id: uuid.UUID, scope: str, state: KillSwitchState) -> None:
        payload = state.model_dump(mode="json")
        async with self._db.session(tenant_id) as s:
            row = (
                await s.execute(select(KillSwitchRow).where(KillSwitchRow.scope == scope))
            ).scalar_one_or_none()
            if row is None:
                s.add(
                    KillSwitchRow(
                        id=self._ids.new_id(),
                        tenant_id=tenant_id,
                        scope=scope,
                        state=payload,
                        updated_at=self._clock.now(),
                    )
                )
            else:
                row.state, row.updated_at = payload, self._clock.now()

    async def engage(
        self, tenant_id: uuid.UUID, *, reason: str, actor: str, scope: str = TENANT_SCOPE
    ) -> KillSwitchState:
        before = await self.get(tenant_id, scope)
        after = engage(before, reason=reason, actor=actor, now=self._clock.now())
        if after != before:
            await self._save(tenant_id, scope, after)
            await audit.append(
                self._db, tenant_id, self._clock, self._ids, actor=actor, action="kill_switch.engage",
                target=scope, before=before.model_dump(mode="json"), after=after.model_dump(mode="json"),
            )  # fmt: skip
        return after

    async def release(
        self, tenant_id: uuid.UUID, *, actor: str, confirmation: str, scope: str = TENANT_SCOPE
    ) -> KillSwitchState:
        before = await self.get(tenant_id, scope)
        after = release(before, actor=actor, now=self._clock.now(), confirmation=confirmation)
        if after != before:
            await self._save(tenant_id, scope, after)
            await audit.append(
                self._db, tenant_id, self._clock, self._ids, actor=actor, action="kill_switch.release",
                target=scope, before=before.model_dump(mode="json"), after=after.model_dump(mode="json"),
            )  # fmt: skip
        return after
