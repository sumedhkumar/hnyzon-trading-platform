"""FR-M11-02 / M11-07 / M11-12 on the SQLite (self-host) backend.

Postgres-only guarantees (RLS, role privileges) live in test_db_postgres.py.
"""

from __future__ import annotations

import asyncio
import sqlite3
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError

from app.core.clock import FakeClock, SequentialIdGenerator
from app.core.errors import TenantContextError
from app.platform import audit
from app.platform.audit import AuditLog
from app.platform.bootstrap import default_tenant_id, ensure_default_tenant
from app.platform.db import models as m
from app.platform.db.session import Database
from tests.builders import T0
from tests.dbutil import migrate_down, migrate_up, seed_chain, u

A, B = u(9001), u(9002)


async def _make_tenants(db: Database, clock: FakeClock) -> None:
    for t, name in ((A, "a"), (B, "b")):
        async with db.session(t) as s:
            s.add(m.Tenant(id=t, name=name, created_at=clock.now()))


def test_every_table_has_tenant_id_except_documented_exemptions() -> None:
    for name, table in m.Base.metadata.tables.items():
        if name in m.TENANT_EXEMPT:
            continue
        col = table.c.get("tenant_id")
        assert col is not None and not col.nullable, f"{name} must have tenant_id NOT NULL"
    assert {"tenant", "instrument"} == m.TENANT_EXEMPT


async def test_migration_up_down_up(tmp_path: Path) -> None:
    f = tmp_path / "mig.sqlite3"
    url = f"sqlite+aiosqlite:///{f.as_posix()}"
    await migrate_up(url)
    con = sqlite3.connect(f)
    tables = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
    assert set(m.Base.metadata.tables) <= tables
    assert con.execute("select count(*) from instrument").fetchone()[0] >= 6
    con.close()
    await migrate_down(url)
    con = sqlite3.connect(f)
    left = {r[0] for r in con.execute("select name from sqlite_master where type='table'")}
    assert left <= {"alembic_version"}
    con.close()
    await migrate_up(url)  # re-applies cleanly


async def test_decimal_round_trip_is_exact(sqlite_db: Database, clock: FakeClock) -> None:
    await _make_tenants(sqlite_db, clock)
    async with sqlite_db.session(A) as s:
        await seed_chain(s, A, 100)
    async with sqlite_db.session(A) as s:
        intent = (await s.execute(select(m.OrderIntentRow))).scalar_one()
        assert intent.qty == Decimal("0.001")
        assert isinstance(intent.qty, Decimal)
        assert intent.created_at == T0 and intent.created_at.tzinfo is not None


async def test_orm_tenant_guard_hides_other_tenants(sqlite_db: Database, clock: FakeClock) -> None:
    await _make_tenants(sqlite_db, clock)
    async with sqlite_db.session(A) as s:
        await seed_chain(s, A, 100)
    async with sqlite_db.session(B) as s:
        await seed_chain(s, B, 200)
    async with sqlite_db.session(A) as s:
        strategies = (await s.execute(select(m.Strategy))).scalars().all()
        assert [x.tenant_id for x in strategies] == [A]
        assert (await s.execute(select(m.Tenant))).scalars().all()[0].id == A
        assert len((await s.execute(select(m.Tenant))).scalars().all()) == 1


async def test_tenant_criteria_not_cached_across_tenants(
    sqlite_db: Database, clock: FakeClock
) -> None:
    """Regression: the same statement shape run for tenant A then B must filter per tenant."""
    await _make_tenants(sqlite_db, clock)
    async with sqlite_db.session(A) as s:
        await seed_chain(s, A, 100)
    async with sqlite_db.session(B) as s:
        await seed_chain(s, B, 200)
    for _ in range(3):
        for t in (A, B, B, A):
            async with sqlite_db.session(t) as s:
                rows = (await s.execute(select(m.Strategy))).scalars().all()
                assert [r.tenant_id for r in rows] == [t]
                me = (await s.execute(select(m.Tenant))).scalars().all()
                assert [r.id for r in me] == [t]


async def test_cross_tenant_write_refused(sqlite_db: Database, clock: FakeClock) -> None:
    await _make_tenants(sqlite_db, clock)
    with pytest.raises(TenantContextError):
        async with sqlite_db.session(A) as s:
            s.add(
                m.Strategy(
                    id=u(1), tenant_id=B, name="x", instrument="XAUUSD", timeframe="M1",
                    created_at=T0,
                )
            )  # fmt: skip
            await s.flush()


async def test_scoped_bulk_update_and_delete_cannot_touch_other_tenant(
    sqlite_db: Database, clock: FakeClock
) -> None:
    await _make_tenants(sqlite_db, clock)
    async with sqlite_db.session(B) as s:
        await seed_chain(s, B, 200)
    async with sqlite_db.session(A) as s:
        res = await s.execute(update(m.Strategy).values(name="hacked"))
        assert res.rowcount == 0
    async with sqlite_db.admin_session() as s:
        assert (await s.execute(select(m.Strategy.name))).scalar_one() != "hacked"


async def test_missing_tenant_context_fails_closed(sqlite_db: Database) -> None:
    with pytest.raises(TenantContextError):
        async with sqlite_db.session(None) as s:
            await s.execute(select(m.Strategy))


@pytest.mark.parametrize("table", m.APPEND_ONLY)
async def test_append_only_tables_reject_update_and_delete(
    sqlite_db: Database, clock: FakeClock, ids: SequentialIdGenerator, table: str
) -> None:
    await _make_tenants(sqlite_db, clock)
    async with sqlite_db.session(A) as s:
        await seed_chain(s, A, 100)
        await AuditLog(s, clock, ids).record(actor="t", action="a", target="x")
    for stmt in (f'UPDATE "{table}" SET tenant_id = tenant_id', f'DELETE FROM "{table}"'):
        with pytest.raises(Exception, match="append-only"):
            async with sqlite_db.admin_session() as s:
                await s.execute(text(stmt))


async def test_idempotency_key_unique_per_tenant(sqlite_db: Database, clock: FakeClock) -> None:
    await _make_tenants(sqlite_db, clock)
    async with sqlite_db.session(A) as s:
        ids = await seed_chain(s, A, 100)
    with pytest.raises(IntegrityError):
        async with sqlite_db.session(A) as s:
            s.add(
                m.OrderIntentRow(
                    id=u(777), tenant_id=A, strategy_id=ids["strategy"], decision_id=ids["decision"],
                    idempotency_key="idem-100", instrument="XAUUSD", venue="paper",
                    environment="PAPER", side="buy", qty=Decimal(1), sl=Decimal(1), created_at=T0,
                )
            )  # fmt: skip


async def test_bootstrap_default_tenant_idempotent_and_deterministic(
    sqlite_db: Database, clock: FakeClock
) -> None:
    t1 = await ensure_default_tenant(sqlite_db, clock)
    t2 = await ensure_default_tenant(sqlite_db, clock)
    assert t1 == t2 == default_tenant_id()
    async with sqlite_db.session(t1) as s:
        assert len((await s.execute(select(m.Tenant))).scalars().all()) == 1


async def test_audit_chain_verifies_and_detects_tamper(
    sqlite_db: Database, clock: FakeClock, ids: SequentialIdGenerator
) -> None:
    await _make_tenants(sqlite_db, clock)
    async with sqlite_db.session(A) as s:
        log = AuditLog(s, clock, ids)
        for i in range(5):
            clock.advance(seconds=1)
            await log.record(
                actor="u",
                action="limit.change",
                target="risk",
                before={"r": i},
                after={"r": i + 1},
                correlation_id=f"c{i}",
            )
    async with sqlite_db.session(A) as s:
        res = await AuditLog(s, clock, ids).verify()
        assert (res.ok, res.checked) == (True, 5)

    # tamper as an admin who can bypass the trigger
    async with sqlite_db.admin_session() as s:
        await s.execute(text("DROP TRIGGER trg_audit_log_no_update"))
        await s.execute(text("UPDATE audit_log SET actor='mallory' WHERE seq=3"))
    async with sqlite_db.session(A) as s:
        res = await AuditLog(s, clock, ids).verify()
        assert res.ok is False and res.first_broken_seq == 3 and "altered" in (res.reason or "")


async def test_audit_detects_deleted_row(
    sqlite_db: Database, clock: FakeClock, ids: SequentialIdGenerator
) -> None:
    await _make_tenants(sqlite_db, clock)
    for _ in range(4):
        await audit.append(sqlite_db, A, clock, ids, actor="u", action="x", target="t")
    async with sqlite_db.admin_session() as s:
        await s.execute(text("DROP TRIGGER trg_audit_log_no_delete"))
        await s.execute(text("DELETE FROM audit_log WHERE seq=2"))
    async with sqlite_db.session(A) as s:
        res = await AuditLog(s, clock, ids).verify()
        assert res.ok is False and res.first_broken_seq == 2


async def test_audit_is_per_tenant(
    sqlite_db: Database, clock: FakeClock, ids: SequentialIdGenerator
) -> None:
    await _make_tenants(sqlite_db, clock)
    await audit.append(sqlite_db, A, clock, ids, actor="u", action="x", target="t")
    await audit.append(sqlite_db, B, clock, ids, actor="u", action="x", target="t")
    async with sqlite_db.session(B) as s:
        rows = (await s.execute(select(m.AuditLogRow))).scalars().all()
        assert [(r.tenant_id, r.seq) for r in rows] == [(B, 1)]


async def test_audit_concurrent_writers_keep_chain_linear(
    sqlite_db: Database, clock: FakeClock, ids: SequentialIdGenerator
) -> None:
    await _make_tenants(sqlite_db, clock)
    await asyncio.gather(
        *(
            audit.append(sqlite_db, A, clock, ids, actor=f"w{i}", action="x", target="t")
            for i in range(8)
        )
    )
    async with sqlite_db.session(A) as s:
        res = await AuditLog(s, clock, ids).verify()
        assert (res.ok, res.checked) == (True, 8)


async def test_audit_requires_tenant_scope(
    sqlite_db: Database, clock: FakeClock, ids: SequentialIdGenerator
) -> None:
    async with sqlite_db.admin_session() as s:
        with pytest.raises(TenantContextError):
            await AuditLog(s, clock, ids).record(actor="u", action="x", target="t")


async def test_ping_and_unique_tenant_ids(sqlite_db: Database) -> None:
    await sqlite_db.ping()
    assert uuid.UUID(int=1) != default_tenant_id()


async def test_migration_runs_via_migrate_up_only_once(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{(tmp_path / 'again.sqlite3').as_posix()}"
    await migrate_up(url)
    await migrate_up(url)  # idempotent
