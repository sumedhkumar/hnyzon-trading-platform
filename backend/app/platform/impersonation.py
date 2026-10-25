"""Consented, audited, read-only support access (FR-M11-10).

A tenant owner grants a named operator (an admin user) access for a limited time and says why. The operator starts a support session
under that grant: it is read-only whatever the owner's role, carries ``impersonated_by`` so every audit line says who really acted,
and stops working the moment the grant is revoked or expires. Without a live grant there is no way in.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import select

from app.core.errors import HnyzonError
from app.core.interfaces import Clock, IdGenerator
from app.platform import audit
from app.platform.auth import LocalAuth, Principal, Role
from app.platform.db.models import AppUser, ImpersonationGrantRow
from app.platform.db.session import Database

MAX_MINUTES = 240


class ImpersonationError(HnyzonError):
    code = "impersonation_refused"
    status = 403


class ImpersonationService:
    def __init__(self, db: Database, clock: Clock, ids: IdGenerator, auth: LocalAuth) -> None:
        self._db, self._clock, self._ids, self._auth = db, clock, ids, auth

    async def grant(
        self, owner: Principal, operator_id: uuid.UUID, reason: str, minutes: int
    ) -> uuid.UUID:
        if owner.impersonated_by is not None:
            raise ImpersonationError("a support session cannot grant further access")
        if not 5 <= minutes <= MAX_MINUTES:
            raise ImpersonationError(f"access can be granted for 5 to {MAX_MINUTES} minutes")
        if len(reason.strip()) < 5:
            raise ImpersonationError("say why support needs access")
        now = self._clock.now()
        async with self._db.session(owner.tenant_id) as s:
            operator = (
                await s.execute(select(AppUser).where(AppUser.id == operator_id))
            ).scalar_one_or_none()
            if operator is None or operator.role != Role.ADMIN.value:
                raise ImpersonationError("access can only be granted to an administrator account")
            grant = ImpersonationGrantRow(
                id=self._ids.new_id(), tenant_id=owner.tenant_id, operator_id=operator_id, reason=reason.strip()[:300],
                granted_by=owner.actor, created_at=now, expires_at=now + timedelta(minutes=minutes),
            )  # fmt: skip
            s.add(grant)
        await audit.append(
            self._db, owner.tenant_id, self._clock, self._ids, actor=owner.actor, action="impersonation.granted", target=str(grant.id),
            after={"operator": str(operator_id), "minutes": minutes, "reason": reason.strip()[:300]},
        )  # fmt: skip
        return grant.id

    async def revoke(self, owner: Principal, grant_id: uuid.UUID) -> None:
        async with self._db.session(owner.tenant_id) as s:
            grant = (
                await s.execute(
                    select(ImpersonationGrantRow).where(ImpersonationGrantRow.id == grant_id)
                )
            ).scalar_one_or_none()
            if grant is None:
                raise ImpersonationError("unknown grant")
            if grant.revoked_at is None:
                grant.revoked_at = self._clock.now()
        await audit.append(
            self._db,
            owner.tenant_id,
            self._clock,
            self._ids,
            actor=owner.actor,
            action="impersonation.revoked",
            target=str(grant_id),
        )

    async def list(self, tenant_id: uuid.UUID) -> list[dict[str, Any]]:
        now = self._clock.now()
        async with self._db.session(tenant_id) as s:
            rows = (
                (
                    await s.execute(
                        select(ImpersonationGrantRow)
                        .order_by(ImpersonationGrantRow.created_at.desc())
                        .limit(50)
                    )
                )
                .scalars()
                .all()
            )
        return [
            {"id": str(r.id), "operator_id": str(r.operator_id), "reason": r.reason, "granted_by": r.granted_by, "expires_at": r.expires_at.isoformat(),
             "active": r.revoked_at is None and r.expires_at > now, "revoked": r.revoked_at is not None}
            for r in rows
        ]  # fmt: skip

    async def start(self, operator: Principal, tenant_id: uuid.UUID, grant_id: uuid.UUID) -> str:
        """Open a read-only support session as the tenant's owner. Returns the session token."""
        now = self._clock.now()
        async with self._db.session(tenant_id) as s:
            grant = (
                await s.execute(
                    select(ImpersonationGrantRow).where(ImpersonationGrantRow.id == grant_id)
                )
            ).scalar_one_or_none()
            if (
                grant is None
                or grant.operator_id != operator.user_id
                or grant.revoked_at is not None
                or grant.expires_at <= now
            ):
                raise ImpersonationError(
                    "there is no active consent for you to act on this account"
                )
            owner = (
                await s.execute(
                    select(AppUser)
                    .where(AppUser.role == Role.OWNER.value)
                    .order_by(AppUser.created_at)
                    .limit(1)
                )
            ).scalar_one_or_none()
            if owner is None:
                raise ImpersonationError("the account has no owner to act as")
            owner_id, expires_at = owner.id, grant.expires_at
        token = await self._auth.create_support_session(
            owner_id, operator.user_id, grant_id, expires_at
        )
        await audit.append(
            self._db, tenant_id, self._clock, self._ids, actor=f"user:{operator.user_id}", action="impersonation.started", target=str(grant_id),
            after={"as": str(owner_id), "read_only": True},
        )  # fmt: skip
        return token
