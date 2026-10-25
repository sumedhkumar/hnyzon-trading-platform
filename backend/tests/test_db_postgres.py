"""Postgres-only guarantees: RLS, role privileges, triggers, advisory-lock audit chain.

Mandatory in CI (TEST_DATABASE_URL). Raw SQL (text()) is used on purpose so the ORM-level tenant
guard cannot mask a missing RLS policy.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.core.clock import FakeClock, SequentialIdGenerator
from app.platform import audit
from app.platform.audit import AuditLog
from app.platform.db import models as m
from tests.builders import T0
from tests.conftest import PgEnv
from tests.dbutil import migrate_down, migrate_up, seed_chain, u

pytestmark = pytest.mark.postgres
A, B = u(9001), u(9002)


async def _tenants_with_data(env: PgEnv, clock: FakeClock) -> None:
    for t, name, base in ((A, "a", 100), (B, "b", 200)):
        async with env.app.session(t) as s:
            s.add(m.Tenant(id=t, name=name, created_at=clock.now()))
            await s.flush()
            await seed_chain(s, t, base)


async def test_app_role_cannot_bypass_rls(pg: PgEnv) -> None:
    async with pg.owner.admin_session() as s:
        row = (
            await s.execute(
                text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname='hnyzon_app'")
            )
        ).one()
        assert (row.rolsuper, row.rolbypassrls) == (False, False)


async def test_rls_enabled_and_forced_on_every_tenant_table(pg: PgEnv) -> None:
    async with pg.owner.admin_session() as s:
        rows = (
            await s.execute(
                text(
                    "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
                    "WHERE relkind='r' AND relnamespace='public'::regnamespace"
                )
            )
        ).all()
    flags = {r.relname: (r.relrowsecurity, r.relforcerowsecurity) for r in rows}
    for name in m.Base.metadata.tables:
        if name == "instrument":
            assert flags[name] == (False, False)
        else:
            assert flags[name] == (True, True), f"RLS not forced on {name}"


async def test_cross_tenant_reads_return_nothing(pg: PgEnv, clock: FakeClock) -> None:
    await _tenants_with_data(pg, clock)
    async with pg.app.session(A) as s:
        for table in ("strategy", "decision", "orders", "fill", "audit_log", "risk_decision"):
            tenants = (await s.execute(text(f'SELECT DISTINCT tenant_id FROM "{table}"'))).scalars()
            assert set(tenants) <= {A}, f"{table} leaks other tenants"
        assert (await s.execute(text("SELECT count(*) FROM strategy"))).scalar_one() == 1
        assert (await s.execute(text("SELECT id FROM tenant"))).scalars().all() == [A]


async def test_no_tenant_context_sees_zero_rows(pg: PgEnv, clock: FakeClock) -> None:
    await _tenants_with_data(pg, clock)
    async with pg.app.admin_session() as s:  # app role, but no set_config
        for table in ("strategy", "decision", "tenant"):
            assert (await s.execute(text(f'SELECT count(*) FROM "{table}"'))).scalar_one() == 0


async def test_cross_tenant_insert_and_modify_blocked(pg: PgEnv, clock: FakeClock) -> None:
    await _tenants_with_data(pg, clock)
    with pytest.raises(DBAPIError, match="row-level security"):
        async with pg.app.session(A) as s:
            await s.execute(
                text(
                    "INSERT INTO strategy (id, tenant_id, name, instrument, timeframe, trigger_mode,"
                    " profile, state, config, created_at) VALUES (:i, :t, 'evil', 'X', 'M1',"
                    " 'ai_filter', 'intraday', 'draft', '{}', now())"
                ),
                {"i": u(5555), "t": B},
            )
    async with pg.app.session(A) as s:
        upd = await s.execute(
            text("UPDATE strategy SET name='hacked' WHERE tenant_id=:t"), {"t": B}
        )
        assert upd.rowcount == 0
        dele = await s.execute(text("DELETE FROM strategy WHERE tenant_id=:t"), {"t": B})
        assert dele.rowcount == 0
    async with pg.owner.admin_session() as s:
        assert (
            await s.execute(text("SELECT name FROM strategy WHERE tenant_id=:t"), {"t": B})
        ).scalar_one() == "s200"


@pytest.mark.parametrize("table", m.APPEND_ONLY)
async def test_append_only_enforced_for_app_role_and_owner(
    pg: PgEnv, clock: FakeClock, ids: SequentialIdGenerator, table: str
) -> None:
    async with pg.app.session(A) as s:
        s.add(m.Tenant(id=A, name="a", created_at=clock.now()))
        await s.flush()
        await seed_chain(s, A, 100)
        await AuditLog(s, clock, ids).record(actor="t", action="a", target="x")
    # app role: privilege revoked
    with pytest.raises(DBAPIError, match="permission denied"):
        async with pg.app.session(A) as s:
            await s.execute(text(f'UPDATE "{table}" SET tenant_id = tenant_id'))
    with pytest.raises(DBAPIError, match="permission denied"):
        async with pg.app.session(A) as s:
            await s.execute(text(f'DELETE FROM "{table}"'))
    # owner/superuser: the trigger still refuses
    for stmt in (f'UPDATE "{table}" SET tenant_id = tenant_id', f'DELETE FROM "{table}"'):
        with pytest.raises(DBAPIError, match="append-only"):
            async with pg.owner.admin_session() as s:
                await s.execute(text(stmt))
    with pytest.raises(DBAPIError, match="append-only"):
        async with pg.owner.admin_session() as s:
            await s.execute(text(f'TRUNCATE "{table}" CASCADE'))


async def test_instrument_is_readable_but_not_writable_by_app(pg: PgEnv) -> None:
    async with pg.app.admin_session() as s:
        assert (await s.execute(text("SELECT count(*) FROM instrument"))).scalar_one() >= 6
    with pytest.raises(DBAPIError, match="permission denied"):
        async with pg.app.admin_session() as s:
            await s.execute(text("DELETE FROM instrument"))
    with pytest.raises(DBAPIError, match="permission denied"):
        async with pg.app.admin_session() as s:
            await s.execute(
                text(
                    "INSERT INTO instrument (id, canonical, venue, venue_symbol, market_type, spec)"
                    " VALUES (:i, 'X', 'mt5', 'X', 'forex', '{}')"
                ),
                {"i": u(1)},
            )


async def test_orm_guard_also_active_on_postgres(pg: PgEnv, clock: FakeClock) -> None:
    await _tenants_with_data(pg, clock)
    async with pg.app.session(B) as s:
        rows = (await s.execute(select(m.Strategy))).scalars().all()
        assert [r.tenant_id for r in rows] == [B]
        intent = (await s.execute(select(m.OrderIntentRow))).scalar_one()
        assert intent.qty == Decimal("0.001") and intent.created_at == T0


async def test_audit_chain_postgres_verify_tamper_concurrency(
    pg: PgEnv, clock: FakeClock, ids: SequentialIdGenerator
) -> None:
    async with pg.app.session(A) as s:
        s.add(m.Tenant(id=A, name="a", created_at=clock.now()))
    await asyncio.gather(
        *(
            audit.append(pg.app, A, clock, ids, actor=f"w{i}", action="x", target="t")
            for i in range(10)
        )
    )
    async with pg.app.session(A) as s:
        res = await AuditLog(s, clock, ids).verify()
        assert (res.ok, res.checked) == (True, 10)
    # superuser tampering: disable triggers for the session, then alter a row
    async with pg.owner.admin_session() as s:
        await s.execute(text("SET LOCAL session_replication_role = replica"))
        await s.execute(text("UPDATE audit_log SET actor='mallory' WHERE seq=4"))
    async with pg.app.session(A) as s:
        res = await AuditLog(s, clock, ids).verify()
        assert res.ok is False and res.first_broken_seq == 4


async def test_migration_down_up_on_postgres(pg: PgEnv) -> None:
    await migrate_down(pg.owner_url)
    async with pg.owner.admin_session() as s:
        left = (
            (
                await s.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY 1")
                )
            )
            .scalars()
            .all()
        )
        assert left == ["alembic_version"]
        fn = (
            await s.execute(
                text("SELECT count(*) FROM pg_proc WHERE proname='hnyzon_forbid_mutation'")
            )
        ).scalar_one()
        assert fn == 0
    await migrate_up(pg.owner_url)
