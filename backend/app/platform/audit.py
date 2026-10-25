"""Append-only, hash-chained audit log (FR-M11-07, ADR 0004).

Each row stores ``prev_hash`` and ``hash = sha256(prev_hash + canonical_json(row))`` per tenant,
so any later edit, deletion or reordering breaks the chain and ``verify`` reports the first bad
sequence number. DB triggers additionally reject UPDATE/DELETE.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import TenantContextError
from app.core.interfaces import Clock, IdGenerator
from app.platform.db.models import AuditLogRow
from app.platform.db.session import Database

GENESIS_HASH = "0" * 64


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    checked: int
    first_broken_seq: int | None = None
    reason: str | None = None


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str, sort_keys=True))


def compute_hash(
    *,
    prev_hash: str,
    tenant_id: uuid.UUID,
    seq: int,
    ts: datetime,
    actor: str,
    action: str,
    target: str,
    before: Any,
    after: Any,
    correlation_id: str | None,
) -> str:
    canonical = json.dumps(
        {
            "tenant_id": str(tenant_id),
            "seq": seq,
            "ts": ts.astimezone(UTC).isoformat(),
            "actor": actor,
            "action": action,
            "target": target,
            "before": before,
            "after": after,
            "correlation_id": correlation_id,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256((prev_hash + canonical).encode()).hexdigest()


def _tenant_of(session: AsyncSession) -> uuid.UUID:
    tid = session.info.get("tenant_id")
    if tid is None:
        raise TenantContextError(
            "audit log needs a tenant-scoped session", missing_input="tenant_id"
        )
    return uuid.UUID(str(tid))


class AuditLog:
    def __init__(self, session: AsyncSession, clock: Clock, ids: IdGenerator) -> None:
        self._s = session
        self._clock = clock
        self._ids = ids

    async def record(
        self,
        *,
        actor: str,
        action: str,
        target: str,
        before: Any = None,
        after: Any = None,
        correlation_id: str | None = None,
    ) -> AuditLogRow:
        """Append one entry inside the caller's transaction (callers must retry on conflict;
        use :func:`append` for a self-contained, retrying write)."""
        tenant = _tenant_of(self._s)
        if self._s.bind is not None and self._s.bind.dialect.name == "postgresql":
            await self._s.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                {"k": f"audit:{tenant}"},
            )
        last = (
            await self._s.execute(
                select(AuditLogRow.seq, AuditLogRow.hash)
                .where(AuditLogRow.tenant_id == tenant)
                .order_by(AuditLogRow.seq.desc())
                .limit(1)
            )
        ).first()
        seq = 1 if last is None else last.seq + 1
        prev = GENESIS_HASH if last is None else last.hash
        ts = self._clock.now()
        before_j, after_j = _jsonable(before), _jsonable(after)
        row = AuditLogRow(
            id=self._ids.new_id(),
            tenant_id=tenant,
            seq=seq,
            ts=ts,
            actor=actor,
            action=action,
            target=target,
            before=before_j,
            after=after_j,
            correlation_id=correlation_id,
            prev_hash=prev,
            hash=compute_hash(
                prev_hash=prev,
                tenant_id=tenant,
                seq=seq,
                ts=ts,
                actor=actor,
                action=action,
                target=target,
                before=before_j,
                after=after_j,
                correlation_id=correlation_id,
            ),
        )
        self._s.add(row)
        await self._s.flush()
        return row

    async def verify(self) -> VerifyResult:
        tenant = _tenant_of(self._s)
        rows = (
            await self._s.execute(
                select(AuditLogRow).where(AuditLogRow.tenant_id == tenant).order_by(AuditLogRow.seq)
            )
        ).scalars()
        prev, expected_seq, checked = GENESIS_HASH, 1, 0
        for row in rows:
            if row.seq != expected_seq:
                return VerifyResult(False, checked, expected_seq, "sequence gap or reorder")
            if row.prev_hash != prev:
                return VerifyResult(False, checked, row.seq, "prev_hash mismatch")
            recomputed = compute_hash(
                prev_hash=row.prev_hash,
                tenant_id=row.tenant_id,
                seq=row.seq,
                ts=row.ts,
                actor=row.actor,
                action=row.action,
                target=row.target,
                before=row.before,
                after=row.after,
                correlation_id=row.correlation_id,
            )
            if recomputed != row.hash:
                return VerifyResult(False, checked, row.seq, "hash mismatch (row altered)")
            prev, expected_seq, checked = row.hash, expected_seq + 1, checked + 1
        return VerifyResult(True, checked)


async def append(
    db: Database,
    tenant_id: uuid.UUID,
    clock: Clock,
    ids: IdGenerator,
    *,
    actor: str,
    action: str,
    target: str,
    before: Any = None,
    after: Any = None,
    correlation_id: str | None = None,
    attempts: int = 12,
) -> AuditLogRow:
    """Self-contained append that retries on sequence races (unique(tenant_id, seq))."""
    last_exc: Exception | None = None
    for attempt in range(attempts):
        try:
            async with db.session(tenant_id) as s:
                return await AuditLog(s, clock, ids).record(
                    actor=actor,
                    action=action,
                    target=target,
                    before=before,
                    after=after,
                    correlation_id=correlation_id,
                )
        except (IntegrityError, DBAPIError) as exc:
            last_exc = exc
            await asyncio.sleep(0.01 * (attempt + 1))
    raise RuntimeError("audit append failed after retries") from last_exc
