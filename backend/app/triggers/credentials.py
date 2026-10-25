"""Webhook credential lifecycle: create / rotate / revoke / list. Every change is audit-logged.

The plaintext secret is returned exactly once (at creation or rotation) and stored only in the key
vault; the database row holds just a reference.
"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from sqlalchemy import select

from app.core.errors import HnyzonError
from app.core.interfaces import Clock, IdGenerator, KeyVault
from app.platform import audit
from app.platform.db.models import WebhookCredential
from app.platform.db.session import Database
from app.triggers.auth import make_credential_id

AuthMode = Literal["token", "hmac"]


class CredentialNotFoundError(HnyzonError):
    code = "credential_not_found"
    status = 404


@dataclass(frozen=True)
class CreatedCredential:
    credential_id: str
    secret: str  # shown once
    mode: str


@dataclass(frozen=True)
class CredentialInfo:
    credential_id: str
    label: str
    mode: str
    created_at: datetime
    revoked_at: datetime | None
    last_used_at: datetime | None


def _ref(credential_id: str) -> str:
    return f"webhook:{credential_id}"


async def create_credential(
    db: Database, vault: KeyVault, clock: Clock, ids: IdGenerator, tenant_id: uuid.UUID,
    *, label: str, mode: AuthMode = "token", actor: str = "system",
) -> CreatedCredential:  # fmt: skip
    credential_id = make_credential_id(tenant_id, secrets.token_urlsafe(18))
    secret = secrets.token_urlsafe(32)
    await vault.put_secret(_ref(credential_id), secret)
    async with db.session(tenant_id) as s:
        s.add(
            WebhookCredential(
                id=credential_id, tenant_id=tenant_id, label=label, auth_mode=mode,
                secret_ref=_ref(credential_id), created_at=clock.now(),
            )
        )  # fmt: skip
    await audit.append(
        db, tenant_id, clock, ids, actor=actor, action="webhook.credential.create",
        target=credential_id, after={"label": label, "mode": mode},
    )  # fmt: skip
    return CreatedCredential(credential_id, secret, mode)


async def _get(db: Database, tenant_id: uuid.UUID, credential_id: str) -> WebhookCredential:
    async with db.session(tenant_id) as s:
        row = (
            await s.execute(select(WebhookCredential).where(WebhookCredential.id == credential_id))
        ).scalar_one_or_none()
    if row is None:
        raise CredentialNotFoundError(
            f"no such credential {credential_id}", missing_input=credential_id
        )
    return row


async def rotate_credential(
    db: Database, vault: KeyVault, clock: Clock, ids: IdGenerator, tenant_id: uuid.UUID,
    credential_id: str, *, actor: str = "system",
) -> CreatedCredential:  # fmt: skip
    row = await _get(db, tenant_id, credential_id)
    if row.revoked_at is not None:
        raise CredentialNotFoundError("credential is revoked", missing_input=credential_id)
    secret = secrets.token_urlsafe(32)
    await vault.put_secret(row.secret_ref, secret)
    await audit.append(
        db, tenant_id, clock, ids, actor=actor, action="webhook.credential.rotate",
        target=credential_id,
    )  # fmt: skip
    return CreatedCredential(credential_id, secret, row.auth_mode)


async def revoke_credential(
    db: Database, vault: KeyVault, clock: Clock, ids: IdGenerator, tenant_id: uuid.UUID,
    credential_id: str, *, actor: str = "system",
) -> None:  # fmt: skip
    row = await _get(db, tenant_id, credential_id)
    async with db.session(tenant_id) as s:
        stored = (
            await s.execute(select(WebhookCredential).where(WebhookCredential.id == credential_id))
        ).scalar_one()
        stored.revoked_at = clock.now()
    await vault.revoke(row.secret_ref)
    await audit.append(
        db, tenant_id, clock, ids, actor=actor, action="webhook.credential.revoke",
        target=credential_id,
    )  # fmt: skip


async def list_credentials(db: Database, tenant_id: uuid.UUID) -> list[CredentialInfo]:
    async with db.session(tenant_id) as s:
        rows = (
            await s.execute(select(WebhookCredential).order_by(WebhookCredential.created_at))
        ).scalars()
        return [
            CredentialInfo(r.id, r.label, r.auth_mode, r.created_at, r.revoked_at, r.last_used_at)
            for r in rows
        ]
