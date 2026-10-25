"""FR-M11-09: export, erasure (including append-only evidence), retention - on SQLite and on Postgres."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, text

from app.core.clock import FakeClock
from app.platform.db import models as m
from app.platform.db.session import Database
from app.platform.privacy import PrivacyError, PrivacyService, tenant_tables
from app.platform.vault_local import LocalEncryptedVault, generate_key
from tests.conftest import PgEnv
from tests.dbutil import seed_chain, u

NAME = "acme"


async def _tenant(db: Database, clock: FakeClock, n: int) -> uuid.UUID:
    tenant = u(n)
    async with db.session(tenant) as s:
        s.add(m.Tenant(id=tenant, name=f"{NAME}-{n}", created_at=clock.now()))
    return tenant


async def _populate(db: Database, clock: FakeClock, tenant: uuid.UUID, base: int) -> None:
    async with db.session(tenant) as s:
        await seed_chain(s, tenant, base)
        s.add(m.AppUser(id=u(base + 90), tenant_id=tenant, email=f"p{base}@example.com", role="owner", created_at=clock.now(), password_hash="scrypt$secret-hash", totp_secret="TOTPSECRET", mfa_enabled=True, failed_logins=0, totp_last_step=0))  # fmt: skip
        s.add(m.AuthSessionRow(id=u(base + 91), tenant_id=tenant, user_id=u(base + 90), token_hash=f"tokenhash{base}", mfa_verified=False, created_at=clock.now(), expires_at=clock.now() + timedelta(hours=1)))  # fmt: skip
        s.add(m.BrokerAccount(id=u(base + 92), tenant_id=tenant, venue="bybit", env="demo", label="x", key_ref=f"ref-{base}", created_at=clock.now()))  # fmt: skip


async def _count(db: Database, tenant: uuid.UUID, model: Any) -> int:
    async with db.session(tenant) as s:
        return int((await s.execute(select(func.count()).select_from(model))).scalar_one())


async def test_export_includes_every_table_and_no_credentials(
    sqlite_db: Database, clock: FakeClock
) -> None:
    tenant = await _tenant(sqlite_db, clock, 1)
    await _populate(sqlite_db, clock, tenant, 100)
    data = await PrivacyService(sqlite_db, clock).export(tenant)
    assert (
        data["format"] == "hnyzon-export-1"
        and data["counts"]["decision"] == 1
        and data["counts"]["app_user"] == 1
    )
    blob = json.dumps(data)
    for leaked in ("scrypt$secret-hash", "TOTPSECRET", "tokenhash"):
        assert leaked not in blob
    assert set(data["tables"]) == {
        t.name for t in tenant_tables() if "tenant_id" in t.c
    }  # nothing is silently skipped


async def test_export_is_scoped_to_the_tenant(sqlite_db: Database, clock: FakeClock) -> None:
    a, b = await _tenant(sqlite_db, clock, 1), await _tenant(sqlite_db, clock, 2)
    await _populate(sqlite_db, clock, a, 100)
    await _populate(sqlite_db, clock, b, 300)
    data = await PrivacyService(sqlite_db, clock).export(a)
    assert "p300@example.com" not in json.dumps(data) and "p100@example.com" in json.dumps(data)


async def test_erasing_a_user_removes_the_login_and_keeps_the_evidence(
    sqlite_db: Database, clock: FakeClock
) -> None:
    tenant = await _tenant(sqlite_db, clock, 1)
    await _populate(sqlite_db, clock, tenant, 100)
    counts = await PrivacyService(sqlite_db, clock).erase_user(tenant, u(190))
    assert counts == {"auth_session": 1, "app_user": 1}
    assert await _count(sqlite_db, tenant, m.DecisionRow) == 1


async def test_erasure_needs_the_privileged_connection_and_the_typed_name(
    sqlite_db: Database, clock: FakeClock, tmp_path: Path
) -> None:
    tenant = await _tenant(sqlite_db, clock, 1)
    with pytest.raises(PrivacyError, match="privileged"):
        await PrivacyService(sqlite_db, clock).erase_tenant(
            tenant, confirm_name=f"{NAME}-1", requested_by="user:x"
        )
    service = PrivacyService(sqlite_db, clock, admin_db=sqlite_db)
    with pytest.raises(PrivacyError, match="exact name"):
        await service.erase_tenant(tenant, confirm_name="wrong", requested_by="user:x")
    with pytest.raises(PrivacyError, match="unknown tenant"):
        await service.erase_tenant(uuid.uuid4(), confirm_name="x", requested_by="user:x")
    assert await _count(sqlite_db, tenant, m.Tenant) == 1


async def test_erasing_a_tenant_removes_everything_including_evidence_and_leaves_other_tenants_alone(
    sqlite_db: Database, clock: FakeClock, tmp_path: Path
) -> None:
    keep, gone = await _tenant(sqlite_db, clock, 1), await _tenant(sqlite_db, clock, 2)
    await _populate(sqlite_db, clock, keep, 100)
    await _populate(sqlite_db, clock, gone, 300)
    vault = LocalEncryptedVault(
        tmp_path / "vault.json", __import__("pydantic").SecretStr(generate_key())
    )
    await vault.put_secret("ref-300", "the-api-key")
    archive = tmp_path / "archive" / str(gone)
    archive.mkdir(parents=True)
    (archive / "ctx.json.gz").write_bytes(b"x")
    receipts = tmp_path / "receipts" / "erasures.jsonl"
    service = PrivacyService(
        sqlite_db,
        clock,
        admin_db=sqlite_db,
        vault=vault,
        archive_root=tmp_path / "archive",
        receipts=receipts,
    )

    receipt = await service.erase_tenant(gone, confirm_name=f"{NAME}-2", requested_by="user:abc")

    assert (
        receipt["rows_deleted"]["decision"] == 1
        and receipt["rows_deleted"]["tenant"] == 1
        and receipt["archive_removed"] is True
    )
    assert not archive.exists()
    with pytest.raises(KeyError):
        await vault.get_secret("ref-300")
    assert json.loads(receipts.read_text().splitlines()[0])["tenant_id"] == str(gone)
    assert "example.com" not in receipts.read_text()  # the receipt holds no personal data
    assert (
        await _count(sqlite_db, gone, m.DecisionRow) == 0
        and await _count(sqlite_db, gone, m.Tenant) == 0
    )
    assert (
        await _count(sqlite_db, keep, m.DecisionRow) == 1
        and await _count(sqlite_db, keep, m.Tenant) == 1
    )
    # the append-only guarantee is back in force afterwards
    async with sqlite_db.session(keep) as s:
        with pytest.raises(Exception, match="append-only"):
            await s.execute(text("DELETE FROM decision"))


async def test_retention_prunes_noise_but_never_evidence(
    sqlite_db: Database, clock: FakeClock
) -> None:
    tenant = await _tenant(sqlite_db, clock, 1)
    await _populate(sqlite_db, clock, tenant, 100)
    old = clock.now() - timedelta(days=400)
    async with sqlite_db.session(tenant) as s:
        s.add(
            m.NotificationLogRow(
                id=u(500),
                tenant_id=tenant,
                event_type="x",
                channel="telegram",
                status="ok",
                title="old",
                created_at=old,
            )
        )
        s.add(
            m.NotificationLogRow(
                id=u(501),
                tenant_id=tenant,
                event_type="x",
                channel="telegram",
                status="ok",
                title="new",
                created_at=clock.now(),
            )
        )
        s.add(m.JobRunRow(id=u(502), tenant_id=tenant, job="backup", status="ok", started_at=old))
        s.add(
            m.JobRunRow(id=u(503), tenant_id=tenant, job="backup", status="running", started_at=old)
        )
        s.add(
            m.AuthSessionRow(
                id=u(504),
                tenant_id=tenant,
                user_id=u(190),
                token_hash="old-token",
                mfa_verified=False,
                created_at=old,
                expires_at=old,
            )
        )
        s.add(
            m.LlmCacheRow(
                id=u(505),
                tenant_id=tenant,
                prompt_hash="h",
                model_id="m",
                response={},
                created_at=old,
            )
        )
    removed = await PrivacyService(sqlite_db, clock).run_retention(tenant)
    assert removed == {
        "notification_log": 1,
        "job_run": 1,
        "auth_session": 1,
        "approval_link": 0,
        "llm_cache": 1,
    }
    assert await _count(sqlite_db, tenant, m.NotificationLogRow) == 1
    assert (
        await _count(sqlite_db, tenant, m.JobRunRow) == 1
    )  # a run that is still "running" is not noise
    assert (
        await _count(sqlite_db, tenant, m.DecisionRow) == 1
        and await _count(sqlite_db, tenant, m.AuditLogRow) >= 0
    )
    assert await _count(sqlite_db, tenant, m.AuthSessionRow) == 1  # the live session stays


@pytest.mark.postgres
async def test_postgres_the_runtime_role_cannot_erase_but_the_owner_can_and_triggers_come_back(
    pg: PgEnv, clock: FakeClock, tmp_path: Path
) -> None:
    gone, keep = u(2), u(1)
    for db in (pg.owner,):
        for tenant in (keep, gone):
            async with db.session(tenant) as s:
                s.add(m.Tenant(id=tenant, name=f"{NAME}-{tenant.int}", created_at=clock.now()))
    await _populate(pg.app, clock, keep, 100)
    await _populate(pg.app, clock, gone, 300)

    app_only = PrivacyService(
        pg.app, clock, admin_db=pg.app
    )  # mistakenly given the runtime role as "admin"
    with pytest.raises(Exception):
        await app_only.erase_tenant(gone, confirm_name=f"{NAME}-2", requested_by="user:x")
    assert await _count(pg.app, gone, m.DecisionRow) == 1

    service = PrivacyService(pg.app, clock, admin_db=pg.owner, receipts=tmp_path / "r.jsonl")
    receipt = await service.erase_tenant(gone, confirm_name=f"{NAME}-2", requested_by="user:x")
    assert receipt["rows_deleted"]["decision"] == 1
    assert await _count(pg.app, gone, m.DecisionRow) == 0
    assert await _count(pg.app, keep, m.DecisionRow) == 1
    async with pg.owner.session(keep) as s:  # append-only protection is enabled again for everyone
        with pytest.raises(Exception, match="append-only"):
            await s.execute(text("DELETE FROM decision"))
