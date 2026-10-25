"""FR-M8-02: every closed position gets an outcome, whoever closed it; the job is idempotent and says what it could not do."""

from __future__ import annotations

import uuid
from dataclasses import replace
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.brokers.registry import BrokerRegistry
from app.core.clock import FakeClock
from app.execution.outcomes import OutcomeRecorder
from app.memory.outcome_sync import OutcomeSync
from app.platform.db import models as m
from app.platform.db.session import Database
from tests.exec_rig import STRATEGY, TENANT, ExecRig
from tests.test_execution_reconciler import NoHistory

D = Decimal


@pytest.fixture
async def rig(sqlite_db: Database, clock: FakeClock) -> ExecRig:
    return await ExecRig(sqlite_db, clock).setup()


def sync(rig: ExecRig, registry: BrokerRegistry | None = None) -> OutcomeSync:
    return OutcomeSync(
        rig.db, registry or rig.registry, OutcomeRecorder(rig.db, rig.clock, rig.ids)
    )


async def outcomes(rig: ExecRig) -> list[m.OutcomeRow]:
    async with rig.db.session(TENANT) as s:
        return list((await s.execute(select(m.OutcomeRow))).scalars())


async def manual_close(rig: ExecRig) -> uuid.UUID:
    res = await rig.executor.execute(await rig.request())
    assert res.order is not None and res.order.position_id is not None
    await rig.executor.close_position(
        TENANT, "paper-1", res.order.position_id, reason="manual", actor="user:1"
    )
    return res.order.position_id and res.intent_id  # type: ignore[return-value]


async def test_a_position_the_platform_closed_gets_its_outcome_exactly_once(rig: ExecRig) -> None:
    await manual_close(rig)
    assert await outcomes(rig) == []  # closed without a price: no outcome yet
    async with rig.db.session(TENANT) as s:  # a stored trade summary waits for it
        decision = (await s.execute(select(m.PositionRecord.decision_id))).scalar_one()
        s.add(
            m.TradeMemoryRow(
                id=uuid.uuid4(),
                tenant_id=TENANT,
                decision_id=decision,
                strategy_id=STRATEGY,
                instrument="XAUUSD",
                summary="s",
                embedding=[0.0],
                created_at=rig.clock.now(),
            )
        )
    first = await sync(rig).run_once(TENANT)
    assert (first.recorded, first.no_history, first.no_risk_amount, first.memory_updated) == (
        1,
        0,
        0,
        1,
    )
    (row,) = await outcomes(rig)
    assert row.decision_id == decision and row.r_multiple is not None
    async with rig.db.session(TENANT) as s:
        memory = (await s.execute(select(m.TradeMemoryRow))).scalar_one()
    assert memory.outcome in ("win", "loss", "breakeven") and memory.r_multiple == row.r_multiple
    second = await sync(rig).run_once(TENANT)
    assert (second.recorded, second.memory_updated) == (0, 0) and len(await outcomes(rig)) == 1


async def test_without_a_history_source_the_gap_is_counted_not_invented(rig: ExecRig) -> None:
    await manual_close(rig)
    blind = BrokerRegistry()
    blind.register(replace(rig.handle, broker=NoHistory(rig.broker)))  # type: ignore[arg-type]
    report = await sync(rig, blind).run_once(TENANT)
    assert (report.recorded, report.no_history) == (0, 1) and await outcomes(rig) == []
    unknown = BrokerRegistry()  # the venue is not even registered any more
    assert (await sync(rig, unknown).run_once(TENANT)).no_history == 1


async def test_a_venue_with_no_record_of_the_position_is_counted(rig: ExecRig) -> None:
    await manual_close(rig)
    rig.broker._closed.clear()  # type: ignore[attr-defined]  # the venue "forgot" it
    assert (await sync(rig).run_once(TENANT)).no_history == 1


async def test_a_history_lookup_that_raises_is_survived(
    rig: ExecRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await manual_close(rig)

    async def boom(*a: object, **k: object) -> None:
        raise RuntimeError("venue down")

    monkeypatch.setattr(rig.broker, "close_info", boom)
    report = await sync(rig).run_once(TENANT)
    assert (report.recorded, report.no_history) == (0, 1)


async def test_a_position_with_no_recorded_risk_cannot_have_an_r_multiple(rig: ExecRig) -> None:
    await manual_close(rig)
    async with rig.db.session(TENANT) as s:
        pos = (await s.execute(select(m.PositionRecord))).scalar_one()
        pos.risk_amount = None
    report = await sync(rig).run_once(TENANT)
    assert (report.recorded, report.no_risk_amount) == (0, 1) and await outcomes(rig) == []
