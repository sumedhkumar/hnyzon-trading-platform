"""Signed, expiring, single-use approve/reject links (FR-M12-03).

A link token is ``<link id>.<nonce>.<signature>``: the signature is an HMAC-SHA256 over the link id, tenant, decision, action,
nonce and expiry, so a token cannot be edited, re-pointed at another decision or extended. The database stores only a hash of the
nonce plus ``used_at``; consuming a link is one conditional ``UPDATE ... WHERE used_at IS NULL`` so two simultaneous clicks cannot
both win, and a restart cannot resurrect a used link.

Opening a link (GET) shows a confirmation page and changes nothing - chat apps and mail scanners pre-fetch URLs, and a pre-fetch
must never approve a trade. Only the POST from that page consumes the token. Approving still goes through the executor's
pre-flight (risk gates, kill switch, venue state); the link only supplies the human confirmation.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from pydantic import SecretStr
from sqlalchemy import select, update

from app.core.interfaces import Clock, IdGenerator
from app.core.models.ops import NotificationAction
from app.platform.db.models import ApprovalLinkRow
from app.platform.db.session import Database

Action = Literal["approve", "reject"]
DEFAULT_TTL = timedelta(minutes=30)


@dataclass(frozen=True)
class LinkInfo:
    link_id: uuid.UUID
    tenant_id: uuid.UUID
    decision_id: uuid.UUID
    action: Action


class LinkError(Exception):
    """Why a link cannot be used. ``reason`` is one of: malformed, forged, expired, used, unknown."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _tenant_hint(tenant_id: uuid.UUID) -> str:
    return tenant_id.hex


class ApprovalService:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        ids: IdGenerator,
        secret: SecretStr,
        *,
        base_url: str,
        ttl: timedelta = DEFAULT_TTL,
    ) -> None:
        self._db, self._clock, self._ids = db, clock, ids
        self._secret = secret.get_secret_value().encode()
        self._base, self._ttl = base_url.rstrip("/"), ttl

    def _sign(
        self,
        link_id: uuid.UUID,
        tenant_id: uuid.UUID,
        decision_id: uuid.UUID,
        action: str,
        nonce: str,
        expires: int,
    ) -> str:
        message = f"{link_id}|{tenant_id}|{decision_id}|{action}|{nonce}|{expires}".encode()
        return _b64(hmac.new(self._secret, message, hashlib.sha256).digest())

    async def create_links(
        self, tenant_id: uuid.UUID, decision_id: uuid.UUID
    ) -> tuple[NotificationAction, NotificationAction]:
        expires_at = self._clock.now() + self._ttl
        links = []
        async with self._db.session(tenant_id) as s:
            for action in ("approve", "reject"):
                link_id, nonce = self._ids.new_id(), secrets.token_urlsafe(18)
                signature = self._sign(
                    link_id, tenant_id, decision_id, action, nonce, int(expires_at.timestamp())
                )
                s.add(ApprovalLinkRow(id=link_id, tenant_id=tenant_id, decision_id=decision_id, action=action, nonce_hash=hashlib.sha256(nonce.encode()).hexdigest(),
                                      expires_at=expires_at, created_at=self._clock.now()))  # fmt: skip
                token = f"{_tenant_hint(tenant_id)}.{link_id.hex}.{nonce}.{signature}"
                links.append(
                    NotificationAction(
                        label=action.capitalize(), url=f"{self._base}/api/v1/approvals/{token}"
                    )
                )
        return links[0], links[1]

    def _parse(self, token: str) -> tuple[uuid.UUID, uuid.UUID, str, str]:
        parts = token.split(".")
        if len(parts) != 4:
            raise LinkError("malformed")
        try:
            return uuid.UUID(hex=parts[0]), uuid.UUID(hex=parts[1]), parts[2], parts[3]
        except ValueError:
            raise LinkError("malformed") from None

    async def inspect(self, token: str) -> LinkInfo:
        """Verify without consuming (what the confirmation page shows). Raises ``LinkError``."""
        tenant_id, link_id, nonce, signature = self._parse(token)
        async with self._db.session(tenant_id) as s:
            row = (
                await s.execute(select(ApprovalLinkRow).where(ApprovalLinkRow.id == link_id))
            ).scalar_one_or_none()
        if row is None:
            raise LinkError("unknown")
        expected = self._sign(
            link_id, tenant_id, row.decision_id, row.action, nonce, int(row.expires_at.timestamp())
        )
        stored_ok = hmac.compare_digest(row.nonce_hash, hashlib.sha256(nonce.encode()).hexdigest())
        if not (hmac.compare_digest(expected, signature) and stored_ok):
            raise LinkError("forged")
        if row.used_at is not None:
            raise LinkError("used")
        if row.expires_at <= self._clock.now():
            raise LinkError("expired")
        return LinkInfo(link_id, tenant_id, row.decision_id, row.action)  # type: ignore[arg-type]

    async def consume(self, token: str) -> LinkInfo:
        """Verify and burn the link. Exactly one caller can ever succeed."""
        info = await self.inspect(token)
        async with self._db.session(info.tenant_id) as s:
            result = await s.execute(
                update(ApprovalLinkRow).where(ApprovalLinkRow.id == info.link_id, ApprovalLinkRow.used_at.is_(None)).values(used_at=self._clock.now())
            )  # fmt: skip
            if result.rowcount != 1:  # type: ignore[attr-defined]
                raise LinkError("used")
            # the sibling link (approve <-> reject) for the same decision is burned as well: one decision, one answer
            await s.execute(
                update(ApprovalLinkRow).where(ApprovalLinkRow.decision_id == info.decision_id, ApprovalLinkRow.used_at.is_(None)).values(used_at=self._clock.now())
            )  # fmt: skip
        return info
