"""FR-M7-08: drift is detected within 60 s by the supervisor loop; one failing step never stops the others."""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import pytest

from app.core.clock import FakeClock
from app.execution.outcomes import OutcomeRecorder
from app.execution.position_manager import PositionManager
from app.execution.reconciler import Mismatch, Reconciler
from app.execution.squareoff import SquareOffService
from app.execution.supervisor import ExecutionSupervisor
from app.platform.db.session import Database
from tests.exec_rig import TENANT, ExecRig

D = Decimal


@pytest.fixture
async def rig(sqlite_db: Database, clock: FakeClock) -> ExecRig:
    return await ExecRig(sqlite_db, clock).setup()


def build(
    rig: ExecRig, alerts: list[Mismatch], texts: list[str], **kw: object
) -> ExecutionSupervisor:
    async def alert(m: Mismatch) -> None:
        alerts.append(m)

    async def text_alert(msg: str) -> None:
        texts.append(msg)

    async def tenants() -> list[uuid.UUID]:
        return [TENANT]

    reconciler = Reconciler(
        rig.store,
        rig.registry,
        rig.executor,
        OutcomeRecorder(rig.db, rig.clock, rig.ids),
        rig.clock,
        alert=alert,
    )
    return ExecutionSupervisor(
        tenants,
        reconciler,
        SquareOffService(rig.store, rig.executor, rig.registry, rig.clock),
        PositionManager(rig.store, rig.executor, rig.registry, rig.clock),
        alert=text_alert,
        **kw,  # type: ignore[arg-type]
    )


async def test_a_tick_runs_every_step_for_every_tenant(rig: ExecRig) -> None:
    await rig.executor.execute(await rig.request())
    report = await build(rig, [], []).tick()
    assert set(report.reconcile) == set(report.square_off) == set(report.management) == {TENANT}
    assert report.clean and report.management[TENANT].managed == 1


async def test_injected_drift_is_alerted_within_sixty_seconds_by_the_running_loop(
    rig: ExecRig,
) -> None:
    pid = (await rig.executor.execute(await rig.request())).order.position_id  # type: ignore[union-attr]
    alerts: list[Mismatch] = []
    slept: list[float] = []

    async def sleep(
        seconds: float,
    ) -> None:  # simulated time: the loop "waits" by advancing the clock
        slept.append(seconds)
        rig.clock.advance(seconds=seconds)
        await asyncio.sleep(0)

    started = rig.clock.now()
    sup = build(
        rig, alerts, [], interval_seconds=rig.settings.reconcile_interval_seconds, sleep=sleep
    )
    await sup.tick()  # a clean book
    assert alerts == []
    await rig.broker.reduce_position(
        pid, D("0.04")
    )  # somebody changes the position behind our back
    sup.start()
    for _ in range(50):
        await asyncio.sleep(0.02)
        if alerts:
            break
    await sup.stop()
    assert [a.kind for a in alerts][:1] == ["qty_mismatch"]
    assert (rig.clock.now() - started).total_seconds() <= 60


async def test_a_failing_step_is_alerted_and_the_other_steps_still_run(rig: ExecRig) -> None:
    await rig.executor.execute(await rig.request())
    texts: list[str] = []
    sup = build(rig, [], texts)

    async def boom(tenant: uuid.UUID):  # type: ignore[no-untyped-def]
        raise RuntimeError("db hiccup")

    sup._square_off.run_once = boom  # type: ignore[method-assign]
    report = await sup.tick()
    assert report.errors == [("square_off", TENANT, "RuntimeError")] and not report.clean
    assert TENANT in report.reconcile and TENANT in report.management  # neighbours unaffected
    assert texts == ["execution supervisor: square_off failed (RuntimeError)"]


async def test_failures_without_an_alert_hook_are_still_reported(rig: ExecRig) -> None:
    sup = build(rig, [], [])
    sup._alert = None

    async def boom(tenant: uuid.UUID):  # type: ignore[no-untyped-def]
        raise RuntimeError("x")

    sup._manager.run_once = boom  # type: ignore[method-assign]
    assert (await sup.tick()).errors


async def test_start_is_idempotent_and_stop_ends_the_loop(rig: ExecRig) -> None:
    async def sleep(seconds: float) -> None:
        await asyncio.sleep(0.01)

    sup = build(rig, [], [], sleep=sleep)
    sup.start()
    first = sup._task
    sup.start()
    assert sup._task is first
    for _ in range(250):  # wait for the first full tick (DB work; slow on a loaded machine)
        if sup.ticks >= 1:
            break
        await asyncio.sleep(0.02)
    await sup.stop()
    assert sup.ticks >= 1 and sup._task is None
    await sup.stop()  # stopping twice is harmless


async def test_run_returns_by_itself_once_stop_is_requested(rig: ExecRig) -> None:
    holder: list[ExecutionSupervisor] = []

    async def sleep(seconds: float) -> None:
        holder[0]._stop.set()

    sup = build(rig, [], [], sleep=sleep)
    holder.append(sup)
    await asyncio.wait_for(sup.run(), 10)
    assert sup.ticks == 1
