"""Data privacy: export, erasure and retention (FR-M11-09).

* **Export** - every table that carries the tenant's rows, as JSON-safe records, minus credentials (password hashes, TOTP secrets,
  session and link hashes, push keys). Broker secrets are never in the database at all (the vault holds them).
* **Erasure** - the journal, orders, fills and the audit log are append-only for the application, on purpose. Erasure on request
  therefore uses a separate *privileged* connection (``HNYZON_ADMIN_DATABASE_URL`` - the table owner) that switches the append-only
  triggers off inside one transaction, deletes the tenant's rows child-first, and switches them on again. The application's own
  database role can never do this. A receipt without personal data (tenant id, time, row counts, who asked) is appended to a file
  outside the database, and vault entries and archived prompt contexts are removed too.
* **Retention** - operational noise (delivery logs, job runs, expired sessions and links, replay cache) is pruned after a fixed
  number of days. Evidence tables are not pruned by age; they leave only through an erasure request.

The audit log records actors as ``user:<uuid>`` and targets as ids, so it holds no e-mail address that an erased person could still be
identified by.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Table, delete, select, text

from app.core.errors import HnyzonError
from app.core.interfaces import Clock, KeyVault
from app.platform.db.ddl import sqlite_append_only_down, sqlite_append_only_up
from app.platform.db.models import (
    APPEND_ONLY,
    TENANT_EXEMPT,
    ApprovalLinkRow,
    AppUser,
    AuthSessionRow,
    Base,
    BrokerAccount,
    JobRunRow,
    LlmCacheRow,
    NotificationLogRow,
)
from app.platform.db.session import Database

# Columns never exported: credentials and bearer material.
SECRET_COLUMNS: frozenset[tuple[str, str]] = frozenset(
    {
        ("app_user", "password_hash"), ("app_user", "totp_secret"), ("auth_session", "token_hash"), ("approval_link", "nonce_hash"),
        ("push_subscription", "p256dh"), ("push_subscription", "auth"), ("webhook_credential", "secret_hash"), ("webhook_credential", "secret_ref"),
    }
)  # fmt: skip
DEFAULT_RETENTION_DAYS: dict[str, int] = {
    "notification_log": 90,
    "job_run": 180,
    "auth_session": 30,
    "approval_link": 30,
    "llm_cache": 90,
}


def _rows(result: Any) -> int:
    return int(getattr(result, "rowcount", 0) or 0)


class PrivacyError(HnyzonError):
    code = "privacy_refused"
    status = 409


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return f"<{len(value)} bytes>"
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if hasattr(value, "as_tuple"):  # Decimal
        return format(value, "f")
    return value


def tenant_tables() -> list[Table]:
    """Tenant-scoped tables, parents before children."""
    return [t for t in Base.metadata.sorted_tables if t.name not in TENANT_EXEMPT]


class PrivacyService:
    def __init__(
        self, db: Database, clock: Clock, *, admin_db: Database | None = None, vault: KeyVault | None = None, archive_root: Path | None = None,
        receipts: Path | None = None, retention_days: dict[str, int] | None = None,
    ) -> None:  # fmt: skip
        self._db, self._clock, self._admin = db, clock, admin_db
        self._vault, self._archive_root, self._receipts = vault, archive_root, receipts
        self._retention = {**DEFAULT_RETENTION_DAYS, **(retention_days or {})}

    # ---- export ----------------------------------------------------------------------------------------------------
    async def export(self, tenant_id: uuid.UUID) -> dict[str, Any]:
        tables: dict[str, list[dict[str, Any]]] = {}
        async with self._db.session(tenant_id) as s:
            for table in tenant_tables():
                if "tenant_id" not in table.c:
                    continue
                rows = (
                    (await s.execute(select(table).where(table.c.tenant_id == tenant_id)))
                    .mappings()
                    .all()
                )
                tables[table.name] = [
                    {
                        k: _jsonable(v)
                        for k, v in row.items()
                        if (table.name, k) not in SECRET_COLUMNS
                    }
                    for row in rows
                ]
            tenant = (
                (
                    await s.execute(
                        select(Base.metadata.tables["tenant"]).where(
                            Base.metadata.tables["tenant"].c.id == tenant_id
                        )
                    )
                )
                .mappings()
                .first()
            )
        return {
            "format": "hnyzon-export-1",
            "exported_at": self._clock.now().isoformat(),
            "tenant": {k: _jsonable(v) for k, v in tenant.items()} if tenant else None,
            "counts": {name: len(rows) for name, rows in tables.items() if rows},
            "tables": tables,
            "notes": [
                "credentials, password hashes and session tokens are never exported",
                "broker secrets live in the key vault, not in the database",
            ],
        }

    # ---- erasure ---------------------------------------------------------------------------------------------------
    async def erase_user(self, tenant_id: uuid.UUID, user_id: uuid.UUID) -> dict[str, int]:
        """Remove one person's login and sessions. Journal and audit rows reference only the pseudonymous id and are kept."""
        counts = {"auth_session": 0, "app_user": 0}
        async with self._db.session(tenant_id) as s:
            counts["auth_session"] = _rows(
                await s.execute(delete(AuthSessionRow).where(AuthSessionRow.user_id == user_id))
            )
            counts["app_user"] = _rows(
                await s.execute(delete(AppUser).where(AppUser.id == user_id))
            )
        return counts

    async def erase_tenant(
        self, tenant_id: uuid.UUID, *, confirm_name: str, requested_by: str
    ) -> dict[str, Any]:
        if self._admin is None:
            raise PrivacyError(
                "erasing journal and audit data needs the privileged database connection: set HNYZON_ADMIN_DATABASE_URL (the table owner) "
                "and run this from the operator console - the application's own role is not allowed to delete evidence",
                missing_input="admin_database_url",
            )
        tenant_table = Base.metadata.tables["tenant"]
        async with self._db.session(tenant_id) as s:
            name = (
                await s.execute(select(tenant_table.c.name).where(tenant_table.c.id == tenant_id))
            ).scalar_one_or_none()
            accounts = (
                await s.execute(
                    select(BrokerAccount.id, BrokerAccount.venue, BrokerAccount.key_ref)
                )
            ).all()
        if name is None:
            raise PrivacyError("unknown tenant")
        if confirm_name != name:
            raise PrivacyError(
                "type the tenant's exact name to confirm erasure", missing_input="confirm_name"
            )
        await self._revoke_secrets(accounts)
        counts = await self._delete_everything(tenant_id, tenant_table)
        removed_archive = False
        if self._archive_root is not None:
            target = self._archive_root / str(tenant_id)
            if target.is_dir():
                shutil.rmtree(target)
                removed_archive = True
        receipt = {
            "tenant_id": str(tenant_id), "erased_at": self._clock.now().isoformat(), "requested_by": requested_by,
            "rows_deleted": {k: v for k, v in counts.items() if v}, "archive_removed": removed_archive,
        }  # fmt: skip
        if self._receipts is not None:
            self._receipts.parent.mkdir(parents=True, exist_ok=True)
            with self._receipts.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(receipt, sort_keys=True) + "\n")
        return receipt

    async def _revoke_secrets(self, accounts: Sequence[Any]) -> None:
        if self._vault is None:
            return
        from app.brokers.factory import (
            vault_refs,
        )  # local: the factory pulls in the broker adapters
        from app.core.enums import Venue

        for account_id, venue, key_ref in accounts:
            refs = {key_ref} if key_ref else set()
            with contextlib.suppress(ValueError):
                refs |= set(vault_refs(Venue(venue), account_id).values())
            for ref in refs:
                await self._vault.revoke(ref)

    async def _delete_everything(self, tenant_id: uuid.UUID, tenant_table: Table) -> dict[str, int]:
        assert self._admin is not None
        counts: dict[str, int] = {}
        children_first = list(reversed(tenant_tables()))
        guarded = [t.name for t in children_first if t.name in APPEND_ONLY]
        async with self._admin.session(tenant_id) as s:
            if self._admin.is_sqlite:
                for name in guarded:
                    for stmt in sqlite_append_only_down(name):
                        await s.execute(text(stmt))
            else:
                for name in guarded:
                    await s.execute(text(f'ALTER TABLE "{name}" DISABLE TRIGGER USER'))
            try:
                for table in children_first:
                    if "tenant_id" in table.c:
                        counts[table.name] = _rows(
                            await s.execute(delete(table).where(table.c.tenant_id == tenant_id))
                        )
                counts["tenant"] = _rows(
                    await s.execute(delete(tenant_table).where(tenant_table.c.id == tenant_id))
                )
            finally:
                if self._admin.is_sqlite:
                    for name in guarded:
                        for stmt in sqlite_append_only_up(name):
                            await s.execute(text(stmt))
                else:
                    for name in guarded:
                        await s.execute(text(f'ALTER TABLE "{name}" ENABLE TRIGGER USER'))
        return counts

    # ---- retention -------------------------------------------------------------------------------------------------
    async def run_retention(self, tenant_id: uuid.UUID) -> dict[str, int]:
        now = self._clock.now()

        def cutoff(table: str) -> datetime:
            return now - timedelta(days=self._retention[table])

        removed: dict[str, int] = {}
        async with self._db.session(tenant_id) as s:
            plan = {
                "notification_log": delete(NotificationLogRow).where(
                    NotificationLogRow.created_at < cutoff("notification_log")
                ),
                "job_run": delete(JobRunRow).where(
                    JobRunRow.started_at < cutoff("job_run"), JobRunRow.status != "running"
                ),
                "auth_session": delete(AuthSessionRow).where(
                    AuthSessionRow.expires_at < cutoff("auth_session")
                ),
                "approval_link": delete(ApprovalLinkRow).where(
                    ApprovalLinkRow.expires_at < cutoff("approval_link")
                ),
                "llm_cache": delete(LlmCacheRow).where(
                    LlmCacheRow.created_at < cutoff("llm_cache")
                ),
            }
            for name, statement in plan.items():
                removed[name] = _rows(await s.execute(statement))
        return removed
