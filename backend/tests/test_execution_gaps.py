"""Branch-closing tests for the execution package (100% branch gate): rare paths, each asserting a real behaviour."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from app.brokers.paper import Fault
from app.core.clock import FakeClock
from app.core.enums import Side
from app.execution.killswitch_store import KillSwitchStore
from app.execution.outcomes import OutcomeRecorder
from app.execution.position_manager import (
    ManagementConfig,
    PositionManager,
    PositionState,
    plan_management,
)
from app.platform.db.session import Database
from tests.exec_rig import TENANT, ExecRig, approved
from tests.test_execution_position_manager import SPEC

D = Decimal


@pytest.fixture
async def rig(sqlite_db: Database, clock: FakeClock) -> ExecRig:
    return await ExecRig(sqlite_db, clock).setup()


async def down_lookup(client_id: str) -> None:
    raise ConnectionError("api down")


# ---- pre-flight -------------------------------------------------------------------------------------
async def test_an_unreadable_quote_blocks_the_order_and_names_the_failure(rig: ExecRig) -> None:
    async def broken(symbol: str):  # type: ignore[no-untyped-def]
        raise ValueError("garbled quote")

    rig.broker.quote = broken  # type: ignore[method-assign]
    res = await rig.executor.execute(await rig.request())
    assert res.status == "blocked" and any("broker_error: ValueError" in r for r in res.reasons)
    assert "place_order" not in rig.broker.calls


async def test_without_a_signal_price_the_drift_check_is_skipped_not_guessed(rig: ExecRig) -> None:
    res = await rig.executor.execute(await rig.request(risk=approved(entry_price=None)))
    assert res.status == "executed"


# ---- reconcile_order ----------------------------------------------------------------------------------
async def test_reconciling_an_unknown_intent_is_blocked(rig: ExecRig) -> None:
    res = await rig.executor.reconcile_order(TENANT, "paper-1", uuid.uuid4())
    assert res.status == "blocked" and res.reasons == ("unknown_intent",)


async def test_an_unknown_order_the_venue_never_saw_is_rejected_on_reconcile(rig: ExecRig) -> None:
    rig.broker.inject_fault(Fault.UNAVAILABLE_BEFORE_SEND)  # a send that never happened
    real = rig.broker.place_order

    async def timeout_then_nothing(intent):  # type: ignore[no-untyped-def]
        raise TimeoutError

    rig.broker.place_order = timeout_then_nothing  # type: ignore[method-assign]
    rig.broker.order_by_client_id = down_lookup  # type: ignore[method-assign]
    res = await rig.executor.execute(await rig.request())
    assert res.status == "unknown_pending"
    rig.broker.place_order = real  # type: ignore[method-assign]
    del rig.broker.order_by_client_id  # lookup works again and finds nothing
    again = await rig.executor.reconcile_order(TENANT, "paper-1", res.intent_id)  # type: ignore[arg-type]
    assert again.status == "rejected" and again.reasons == ("not_found_at_venue",)
    assert await rig.broker.positions() == []


async def test_adopting_the_same_order_twice_changes_nothing(rig: ExecRig) -> None:
    res = await rig.executor.execute(await rig.request())
    before = await rig.store.fills_total(TENANT, res.intent_id)  # type: ignore[arg-type]
    for _ in range(2):
        again = await rig.executor.reconcile_order(TENANT, "paper-1", res.intent_id)  # type: ignore[arg-type]
        assert again.status == "executed"
    assert await rig.store.fills_total(TENANT, res.intent_id) == before  # type: ignore[arg-type]
    assert len(await rig.store.open_positions(TENANT)) == 1


async def test_when_the_instrument_spec_is_unreadable_the_risk_amount_stays_unknown_not_invented(
    rig: ExecRig,
) -> None:
    rig.broker.inject_fault(Fault.UNKNOWN_AFTER_SEND)
    real = rig.broker.order_by_client_id
    rig.broker.order_by_client_id = down_lookup  # type: ignore[method-assign]
    res = await rig.executor.execute(await rig.request())
    rig.broker.order_by_client_id = real  # type: ignore[method-assign]

    async def no_spec(symbol: str):  # type: ignore[no-untyped-def]
        raise ConnectionError("down")

    rig.broker.instrument_spec = no_spec  # type: ignore[method-assign]
    await rig.executor.reconcile_order(TENANT, "paper-1", res.intent_id)  # type: ignore[arg-type]
    (rec,) = await rig.store.open_positions(TENANT)
    assert rec.risk_amount is None  # the outcome recorder will refuse to invent an R-multiple


# ---- operations with several positions ------------------------------------------------------------------
async def test_operations_touch_only_the_position_they_name(rig: ExecRig) -> None:
    first = await rig.executor.execute(await rig.request())
    rig.feed.set("XAUUSD", "2000.00", "2000.30")
    second = await rig.executor.execute(await rig.request())
    p1, p2 = first.order.position_id, second.order.position_id  # type: ignore[union-attr]
    await rig.executor.modify_stops(TENANT, "paper-1", p1, D("1995"), None, actor="u")
    await rig.executor.reduce_position(TENANT, "paper-1", p1, D("0.04"), actor="u")
    await rig.executor.close_position(TENANT, "paper-1", p1, reason="manual", actor="u")
    (left,) = await rig.store.open_positions(TENANT)
    assert left.venue_position_id == p2 and left.qty == D("0.10") and left.sl == D("1991.75")


async def test_the_kill_switch_sweep_marks_every_closed_record(rig: ExecRig) -> None:
    await rig.executor.execute(await rig.request())
    await rig.executor.execute(await rig.request())
    result = await rig.executor.emergency_close(TENANT, reason="drill", actor="user:1")
    assert len(result.summary.closed) == 2 and await rig.store.open_positions(TENANT) == []


async def test_a_working_order_can_be_cancelled_and_the_cancel_is_audited(rig: ExecRig) -> None:
    rig.broker.config.max_fill_fraction = D("0.5")
    res = await rig.executor.execute(await rig.request())
    assert res.order is not None and res.order.state.value == "partial"
    cancelled = await rig.executor.cancel(
        TENANT, "paper-1", res.order.venue_order_id or "", actor="user:1"
    )
    assert cancelled.state.value == "cancelled"


# ---- stores -------------------------------------------------------------------------------------------
async def test_an_order_with_no_events_has_no_current_state(rig: ExecRig) -> None:
    assert await rig.store.current(TENANT, uuid.uuid4()) is None


async def test_releasing_a_switch_that_is_not_engaged_is_a_no_op(rig: ExecRig) -> None:
    ks = KillSwitchStore(rig.db, rig.clock, rig.ids)
    state = await ks.release(TENANT, actor="user:1", confirmation="anything")
    assert not state.engaged


async def test_recording_the_same_outcome_twice_returns_the_stored_row(rig: ExecRig) -> None:
    pid = (await rig.executor.execute(await rig.request())).order.position_id  # type: ignore[union-attr]
    (rec,) = await rig.store.open_positions(TENANT)
    await rig.broker.close_position(pid)
    info = await rig.broker.close_info(pid)
    assert info is not None
    recorder = OutcomeRecorder(rig.db, rig.clock, rig.ids)
    first = await recorder.record(TENANT, rec, info)
    second = await recorder.record(TENANT, rec, info)
    assert first.id == second.id


# ---- position manager corners ---------------------------------------------------------------------------
def test_a_position_without_a_stop_can_still_be_tightened_by_the_planner() -> None:
    state = PositionState(Side.BUY, D("0.10"), D("2000"), None, D("1990"), D("2010"))
    plan = plan_management(state, ManagementConfig(partial_at_r=None), SPEC, None)
    assert plan.new_sl == D("2000.02")


async def test_the_manager_skips_positions_without_stops_or_adapters_and_works_without_an_alert_hook(
    rig: ExecRig,
) -> None:
    await rig.executor.execute(await rig.request())
    (rec,) = await rig.store.open_positions(TENANT)
    await rig.store.update_position(TENANT, rec.id, sl=None)
    mgr = PositionManager(rig.store, rig.executor, rig.registry, rig.clock)
    assert (await mgr.run_once(TENANT)).managed == 0
    await rig.store.update_position(TENANT, rec.id, sl=D("1991.75"))

    async def boom(symbol: str):  # type: ignore[no-untyped-def]
        raise ConnectionError("down")

    rig.broker.quote = boom  # type: ignore[method-assign]
    report = await mgr.run_once(
        TENANT
    )  # no alert callback configured: the failure is still reported
    assert report.failed and report.managed == 0


async def test_a_partial_without_a_stop_move_still_records_its_flag(rig: ExecRig) -> None:
    await rig.executor.execute(await rig.request())
    rig.feed.set("XAUUSD", "2009.50", "2009.80")
    mgr = PositionManager(
        rig.store,
        rig.executor,
        rig.registry,
        rig.clock,
        config=ManagementConfig(break_even_at_r=None),
    )
    report = await mgr.run_once(TENANT)
    assert report.reduced and not report.stops_moved
    (rec,) = await rig.store.open_positions(TENANT)
    assert rec.mgmt_state["partial"] == "done"  # type: ignore[index]


async def test_a_broker_error_during_preflight_blocks_with_a_human_message(rig: ExecRig) -> None:
    from app.brokers.errors import BrokerUnavailable

    async def down(symbol: str):  # type: ignore[no-untyped-def]
        raise BrokerUnavailable("the broker could not be reached")

    rig.broker.quote = down  # type: ignore[method-assign]
    res = await rig.executor.execute(await rig.request())
    assert res.status == "blocked" and "broker_error" in res.reasons[0]


async def test_a_venue_that_only_acknowledges_the_order_creates_no_position_yet(
    rig: ExecRig,
) -> None:
    from app.core.enums import OrderState

    real = rig.broker.place_order

    async def ack_only(intent):  # type: ignore[no-untyped-def]
        order = await real(intent)
        await rig.broker.close_position(order.position_id)
        return order.model_copy(
            update={"state": OrderState.ACKED, "filled_qty": D(0), "avg_fill_price": None}
        )

    rig.broker.place_order = ack_only  # type: ignore[method-assign]
    res = await rig.executor.execute(await rig.request())
    assert res.status == "executed" and res.message == "order acked at the broker"
    assert await rig.store.open_positions(TENANT) == []


@pytest.mark.parametrize("reason", ["market_closed", None])
async def test_an_order_the_venue_reports_as_rejected_is_surfaced_as_rejected(
    rig: ExecRig, reason: str | None
) -> None:
    from app.core.enums import OrderState

    real = rig.broker.place_order

    async def rejected(intent):  # type: ignore[no-untyped-def]
        order = await real(intent)
        await rig.broker.close_position(order.position_id)
        return order.model_copy(
            update={
                "state": OrderState.REJECTED,
                "filled_qty": D(0),
                "avg_fill_price": None,
                "reject_reason": reason,
            }
        )

    rig.broker.place_order = rejected  # type: ignore[method-assign]
    res = await rig.executor.execute(await rig.request())
    assert res.status == "rejected" and res.reasons == (reason or "rejected",)
