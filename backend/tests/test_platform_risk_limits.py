"""Risk-limit persistence: cooling-off survives restarts, every decision is audit-logged, tenants are isolated."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select, text

from app.core.clock import FakeClock, SequentialIdGenerator
from app.platform.audit import AuditLog
from app.platform.db import models as m
from app.platform.db.session import Database
from app.platform.risk_limits import RiskLimitsRepository
from app.risk.limits import RiskLimits
from tests.conftest import PgEnv
from tests.dbutil import u

A, B = u(9001), u(9002)
D = Decimal


async def tenants(db: Database, clock: FakeClock) -> None:
    for t, name in ((A, "a"), (B, "b")):
        async with db.session(t) as s:
            s.add(m.Tenant(id=t, name=name, created_at=clock.now()))


async def scenario(db: Database, clock: FakeClock) -> None:
    ids = SequentialIdGenerator(7000)
    repo = RiskLimitsRepository(db, clock, ids)
    assert await repo.effective(A) == RiskLimits()  # untouched tenants run on the safe defaults

    proposal = RiskLimits(risk_pct=D("0.5"), confidence_floor=50, allowed_instruments=("XAUUSD",))
    rec, events = await repo.propose(A, proposal, actor="alice")
    decisions = {e.field: e.decision for e in events}
    assert decisions["risk_pct"] == "applied" and decisions["confidence_floor"] == "scheduled"
    assert rec.effective.risk_pct == D("0.5") and rec.effective.confidence_floor == 65
    assert {p.field for p in rec.pending} >= {"confidence_floor"}

    clock.advance(hours=23)
    assert (
        await repo.effective(A)
    ).confidence_floor == 65  # still cooling off (state lives in the DB)
    clock.advance(hours=2)
    fresh = RiskLimitsRepository(db, clock, ids)  # a brand-new instance == a process restart
    after = await fresh.effective(A)
    assert after.confidence_floor == 50 and after.risk_pct == D("0.5")
    assert await repo.effective(B) == RiskLimits()  # tenant B never sees A's limits

    strategy = uuid.uuid4()
    assert (
        await repo.effective_for(A, strategy)
    ).confidence_floor == 50  # falls back to the tenant record
    await repo.propose(A, RiskLimits(risk_pct=D("0.25")), actor="alice", scope=str(strategy))
    assert (await repo.effective_for(A, strategy)).risk_pct == D("0.25")  # strategy override wins

    async with db.session(A) as s:
        actions = [
            r.action
            for r in (await s.execute(select(m.AuditLogRow).order_by(m.AuditLogRow.seq))).scalars()
        ]
        assert {
            "risk_limits.applied",
            "risk_limits.scheduled",
            "risk_limits.cooling_off_elapsed",
        } <= set(actions)
        assert (await AuditLog(s, clock, ids).verify()).ok
    _, no_events = await repo.propose(A, after, actor="alice")
    assert no_events == ()  # nothing changed => no events and no audit noise


async def test_limits_repository_on_sqlite(sqlite_db: Database, clock: FakeClock) -> None:
    await tenants(sqlite_db, clock)
    await scenario(sqlite_db, clock)


@pytest.mark.postgres
async def test_limits_repository_on_postgres_with_rls(pg: PgEnv, clock: FakeClock) -> None:
    await tenants(pg.app, clock)
    await scenario(pg.app, clock)
    async with pg.app.session(B) as s:  # raw SQL: RLS (not the ORM guard) hides tenant A's rows
        assert (await s.execute(text("SELECT count(*) FROM risk_limits"))).scalar_one() == 0
