"""The execution path on real Postgres under RLS (app role): same behaviour as SQLite, plus isolation guarantees."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.core.clock import FakeClock
from app.execution.outcomes import OutcomeRecorder
from app.execution.position_manager import PositionManager
from app.execution.reconciler import Reconciler
from app.platform.db import models as m
from tests.conftest import PgEnv
from tests.exec_rig import TENANT, ExecRig

pytestmark = pytest.mark.postgres
D = Decimal
OTHER = uuid.UUID(int=9002)


async def test_trade_manage_reconcile_and_kill_switch_work_under_rls(
    pg: PgEnv, clock: FakeClock
) -> None:
    rig = await ExecRig(pg.app, clock).setup()
    res = await rig.executor.execute(await rig.request())
    assert res.status == "executed"
    pid = res.order.position_id  # type: ignore[union-attr]

    rig.feed.set("XAUUSD", "2009.50", "2009.80")
    manager = PositionManager(rig.store, rig.executor, rig.registry, clock)
    report = await manager.run_once(TENANT)
    assert report.reduced == [pid] and report.stops_moved == [pid]
    (rec,) = await rig.store.open_positions(TENANT)
    assert rec.mgmt_state == {
        "initial_sl": "1991.75",
        "partial": "done",
        "break_even": "done",
    }  # JSONB round trip

    rig.feed.set("XAUUSD", "1999.00", "1999.30")
    await rig.broker.process()
    reconciler = Reconciler(
        rig.store, rig.registry, rig.executor, OutcomeRecorder(pg.app, clock, rig.ids), clock
    )
    done = await reconciler.run_once(TENANT)
    assert done.positions_closed == 1 and done.clean
    async with pg.app.session(TENANT) as s:
        assert (await s.execute(text("SELECT count(*) FROM outcome"))).scalar_one() == 1

    rig.feed.set("XAUUSD", "2000.00", "2000.30")
    await rig.executor.execute(await rig.request())
    sweep = await rig.executor.emergency_close(TENANT, reason="drill", actor="user:1")
    assert len(sweep.summary.closed) == 1
    blocked = await rig.executor.execute(await rig.request())
    assert blocked.status == "blocked" and blocked.reasons[0].startswith("kill_switch")


async def test_another_tenant_sees_none_of_the_execution_tables(
    pg: PgEnv, clock: FakeClock
) -> None:
    rig = await ExecRig(pg.app, clock).setup()
    await rig.executor.execute(await rig.request())
    await rig.executor.emergency_close(TENANT, reason="drill", actor="user:1")
    async with pg.app.session(OTHER) as s:
        s.add(m.Tenant(id=OTHER, name="other", created_at=clock.now()))
    async with pg.app.session(OTHER) as s:
        for table in (
            "position_record",
            "kill_switch",
            "orders",
            "order_event",
            "order_intent",
            "fill",
            "audit_log",
        ):
            count = (await s.execute(text(f'SELECT count(*) FROM "{table}"'))).scalar_one()
            assert count == 0, f"{table} leaks across tenants"
    async with pg.app.session(
        OTHER
    ) as s:  # writing a row for someone else's tenant is refused by the policy
        with pytest.raises(DBAPIError):
            await s.execute(
                text(
                    "INSERT INTO kill_switch (id, tenant_id, scope, state, updated_at) "
                    "VALUES (:i, :t, 'tenant', '{}', now())"
                ),
                {"i": uuid.uuid4(), "t": TENANT},
            )


async def test_order_history_is_append_only_for_the_app_role(pg: PgEnv, clock: FakeClock) -> None:
    rig = await ExecRig(pg.app, clock).setup()
    await rig.executor.execute(await rig.request())
    async with pg.app.session(TENANT) as s:
        with pytest.raises(DBAPIError):
            await s.execute(text("UPDATE order_event SET state='filled'"))
    async with pg.app.session(TENANT) as s:
        with pytest.raises(DBAPIError):
            await s.execute(text("DELETE FROM order_event"))
