"""FR-M7-08 + outcome sync: the reconciler finds drift, resolves what it can, never trades."""

from __future__ import annotations

import uuid
from dataclasses import replace
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.brokers.paper import Fault, PaperBroker
from app.brokers.registry import BrokerRegistry
from app.core.clock import FakeClock
from app.core.enums import OrderState, OutcomeResult, Venue
from app.execution.outcomes import BREAKEVEN_R, MissingRiskError, OutcomeRecorder, classify
from app.execution.reconciler import Mismatch, Reconciler
from app.platform.db import models as m
from app.platform.db.session import Database
from tests.builders import order_intent
from tests.exec_rig import STRATEGY, TENANT, ExecRig

D = Decimal


class Capture:
    def __init__(self) -> None:
        self.alerts: list[Mismatch] = []
        self.paused: list[tuple[uuid.UUID, str]] = []

    async def alert(self, mm: Mismatch) -> None:
        self.alerts.append(mm)

    async def pause(self, tenant: uuid.UUID, strategy: uuid.UUID | None, reason: str) -> None:
        assert strategy is not None
        self.paused.append((strategy, reason))


@pytest.fixture
async def rig(sqlite_db: Database, clock: FakeClock) -> ExecRig:
    return await ExecRig(sqlite_db, clock).setup()


@pytest.fixture
def cap() -> Capture:
    return Capture()


def make(rig: ExecRig, cap: Capture) -> Reconciler:
    outcomes = OutcomeRecorder(rig.db, rig.clock, rig.ids)
    return Reconciler(
        rig.store, rig.registry, rig.executor, outcomes, rig.clock, alert=cap.alert, pause=cap.pause
    )


async def open_trade(rig: ExecRig) -> str:
    res = await rig.executor.execute(await rig.request())
    assert res.order is not None and res.order.position_id
    return res.order.position_id


async def outcomes(rig: ExecRig) -> list[m.OutcomeRow]:
    async with rig.db.session(TENANT) as s:
        return list((await s.execute(select(m.OutcomeRow))).scalars())


# ---- normal bracket exits -------------------------------------------------------------------------
async def test_a_clean_book_reports_clean(rig: ExecRig, cap: Capture) -> None:
    await open_trade(rig)
    report = await make(rig, cap).run_once(TENANT)
    assert report.clean and report.mismatches == [] and cap.alerts == [] and cap.paused == []


async def test_stop_loss_exit_closes_the_record_and_writes_a_loss_outcome(
    rig: ExecRig, cap: Capture
) -> None:
    await open_trade(rig)
    rig.feed.set("XAUUSD", "1991.00", "1991.30")
    await rig.broker.process()
    rec = make(rig, cap)
    report = await rec.run_once(TENANT)
    assert report.clean and report.positions_closed == 1
    assert [x.kind for x in report.mismatches] == ["closed_at_venue"]
    assert await rig.store.open_positions(TENANT) == []
    (out,) = await outcomes(rig)
    assert out.result == OutcomeResult.LOSS.value and out.r_multiple < 0 and out.pnl < 0
    again = await rec.run_once(TENANT)  # idempotent: nothing left to reconcile
    assert again.mismatches == [] and len(await outcomes(rig)) == 1


async def test_take_profit_exit_writes_a_win_with_r_multiple_from_recorded_risk(
    rig: ExecRig, cap: Capture
) -> None:
    pid = await open_trade(rig)
    rig.feed.set("XAUUSD", "2017.00", "2017.30")
    await rig.broker.process()
    await make(rig, cap).run_once(TENANT)
    (out,) = await outcomes(rig)
    assert out.result == OutcomeResult.WIN.value
    info = await rig.broker.close_info(pid)
    assert info is not None
    assert out.r_multiple == ((info.pnl - info.fees) / D("82.5")).quantize(D("0.0001"))


class NoHistory:
    """A venue adapter that cannot tell us how a position ended (no HistorySource)."""

    def __init__(self, inner: PaperBroker) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


async def test_exit_without_stops_or_history_is_an_alert_not_a_silent_close(
    rig: ExecRig, cap: Capture
) -> None:
    pid = await open_trade(rig)
    (rec,) = await rig.store.open_positions(TENANT)
    await rig.store.update_position(TENANT, rec.id, sl=None, tp=None)
    await rig.broker.close_position(pid)
    blind = BrokerRegistry()
    blind.register(replace(rig.handle, broker=NoHistory(rig.broker)))  # type: ignore[arg-type]
    rec_ = Reconciler(
        rig.store, blind, rig.executor, OutcomeRecorder(rig.db, rig.clock, rig.ids), rig.clock,
        alert=cap.alert, pause=cap.pause,
    )  # fmt: skip
    report = await rec_.run_once(TENANT)
    assert [x.kind for x in report.mismatches] == ["missing_at_venue"] and not report.clean
    assert [a.kind for a in cap.alerts] == ["missing_at_venue"]
    assert await outcomes(rig) == []  # no evidence => no invented outcome
    assert await rig.store.open_positions(TENANT) == []


async def test_close_without_a_recorded_risk_amount_still_closes_but_skips_the_outcome(
    rig: ExecRig, cap: Capture
) -> None:
    await open_trade(rig)
    (rec,) = await rig.store.open_positions(TENANT)
    await rig.store.update_position(TENANT, rec.id, risk_amount=None)
    rig.feed.set("XAUUSD", "1991.00", "1991.30")
    await rig.broker.process()
    report = await make(rig, cap).run_once(TENANT)
    assert report.positions_closed == 1 and await outcomes(rig) == []


# ---- drift ----------------------------------------------------------------------------------------
async def test_orphan_system_position_alerts_and_pauses_its_strategy(
    rig: ExecRig, cap: Capture
) -> None:
    tag = f"hnyzon:{STRATEGY.hex[:8]}"
    await rig.broker.place_order(order_intent(tags=(tag,), idempotency_key="dec-orphan"))
    report = await make(rig, cap).run_once(TENANT)
    assert [x.kind for x in report.mismatches] == ["orphan_at_venue"]
    assert report.paused == [STRATEGY] and [p[0] for p in cap.paused] == [STRATEGY]


async def test_orphan_with_unknown_strategy_prefix_alerts_without_pausing(
    rig: ExecRig, cap: Capture
) -> None:
    await rig.broker.place_order(
        order_intent(tags=("hnyzon:deadbeef",), idempotency_key="dec-o2-0001")
    )
    report = await make(rig, cap).run_once(TENANT)
    assert [x.kind for x in report.mismatches] == ["orphan_at_venue"]
    assert report.paused == [] and cap.paused == []


async def test_positions_not_tagged_by_the_system_are_ignored(rig: ExecRig, cap: Capture) -> None:
    await rig.broker.place_order(order_intent(tags=("manual",), idempotency_key="dec-man-0001"))
    report = await make(rig, cap).run_once(TENANT)
    assert report.mismatches == []  # the user's own positions are none of our business


async def test_quantity_drift_corrects_the_record_alerts_and_pauses(
    rig: ExecRig, cap: Capture
) -> None:
    pid = await open_trade(rig)
    await rig.broker.reduce_position(pid, D("0.04"))
    report = await make(rig, cap).run_once(TENANT)
    assert "qty_mismatch" in [x.kind for x in report.mismatches]
    assert report.paused == [STRATEGY]
    (rec,) = await rig.store.open_positions(TENANT)
    assert rec.qty == D("0.06")


async def test_stop_drift_corrects_the_record_and_alerts_without_pausing(
    rig: ExecRig, cap: Capture
) -> None:
    pid = await open_trade(rig)
    await rig.broker.modify_stops(pid, D("1995"), None)
    report = await make(rig, cap).run_once(TENANT)
    assert [x.kind for x in report.mismatches] == ["stops_mismatch"] and report.paused == []
    (rec,) = await rig.store.open_positions(TENANT)
    assert rec.sl == D("1995")
    assert (await make(rig, cap).run_once(TENANT)).clean  # corrected => stays quiet


async def test_unreachable_broker_is_reported_and_nothing_is_closed_on_no_information(
    rig: ExecRig, cap: Capture
) -> None:
    await open_trade(rig)

    async def down() -> None:
        raise ConnectionError("down")

    rig.broker.positions = down  # type: ignore[method-assign]
    report = await make(rig, cap).run_once(TENANT)
    assert [x.kind for x in report.mismatches] == ["broker_unreachable"] and cap.paused == []
    assert len(await rig.store.open_positions(TENANT)) == 1


async def test_alerts_are_optional(rig: ExecRig) -> None:
    await rig.broker.place_order(
        order_intent(tags=("hnyzon:deadbeef",), idempotency_key="dec-o3-0001")
    )
    outcomes_ = OutcomeRecorder(rig.db, rig.clock, rig.ids)
    quiet = Reconciler(rig.store, rig.registry, rig.executor, outcomes_, rig.clock)
    assert not (await quiet.run_once(TENANT)).clean


# ---- unknown orders -------------------------------------------------------------------------------
async def test_unknown_order_is_resolved_by_lookup_and_adopted_without_resending(
    rig: ExecRig, cap: Capture
) -> None:
    rig.broker.inject_fault(Fault.UNKNOWN_AFTER_SEND)
    real = rig.broker.order_by_client_id

    async def down(client_id: str) -> None:
        raise ConnectionError("api down")

    rig.broker.order_by_client_id = down  # type: ignore[method-assign]
    res = await rig.executor.execute(await rig.request())
    assert res.status == "unknown_pending"
    rec = make(rig, cap)
    first = await rec.run_once(TENANT)  # lookup still down: stays unresolved, loudly
    kinds = [x.kind for x in first.mismatches]
    assert "order_unresolved" in kinds and not first.clean
    assert "orphan_at_venue" in kinds  # the venue shows a tagged position we cannot attribute yet
    rig.broker.order_by_client_id = real  # type: ignore[method-assign]
    second = await rec.run_once(TENANT)
    assert second.orders_resolved == 1 and second.clean
    assert rig.broker.calls.count("place_order") == 1  # never re-sent
    assert len(await rig.store.open_positions(TENANT)) == 1


async def sent_but_unseen(rig: ExecRig) -> None:
    """An intent the executor marked SENT whose order the venue does not (yet) show."""
    intent = order_intent(
        id=uuid.UUID(int=91_001),
        tenant_id=TENANT,
        strategy_id=STRATEGY,
        decision_id=await rig.decision(),
        idempotency_key="dec-inflight-1",
    )
    assert await rig.store.create_intent(intent)
    await rig.store.record_state(TENANT, intent.id, OrderState.SENT)


async def test_in_flight_order_not_yet_visible_is_informational(rig: ExecRig, cap: Capture) -> None:
    await sent_but_unseen(rig)

    async def none(client_id: str) -> None:
        return None

    rig.broker.order_by_client_id = none  # type: ignore[method-assign]
    report = await make(rig, cap).run_once(TENANT)
    assert [(x.kind, x.severity) for x in report.mismatches] == [("order_unresolved", "info")]
    assert report.clean


async def test_orders_of_other_venues_are_left_alone(rig: ExecRig, cap: Capture) -> None:
    await sent_but_unseen(rig)
    other = BrokerRegistry()
    other.register(replace(rig.handle, venue=Venue.BYBIT))
    outcomes_ = OutcomeRecorder(rig.db, rig.clock, rig.ids)
    report = await Reconciler(rig.store, other, rig.executor, outcomes_, rig.clock).run_once(TENANT)
    assert report.orders_resolved == 0 and not any(
        x.kind == "order_unresolved" for x in report.mismatches
    )


async def test_reconciler_never_calls_an_order_method(rig: ExecRig, cap: Capture) -> None:
    await open_trade(rig)
    rig.feed.set("XAUUSD", "1991.00", "1991.30")
    await rig.broker.process()
    before = list(rig.broker.calls)
    await make(rig, cap).run_once(TENANT)
    assert rig.broker.calls == before


# ---- outcomes -------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("r", "expected"),
    [
        (D("1.5"), OutcomeResult.WIN),
        (D("-1"), OutcomeResult.LOSS),
        (BREAKEVEN_R - D("0.001"), OutcomeResult.BREAKEVEN),
        (-(BREAKEVEN_R - D("0.001")), OutcomeResult.BREAKEVEN),
        (BREAKEVEN_R, OutcomeResult.WIN),
        (-BREAKEVEN_R, OutcomeResult.LOSS),
    ],
)
def test_outcome_classification(r: Decimal, expected: OutcomeResult) -> None:
    assert classify(r) is expected


async def test_outcome_without_a_recorded_risk_amount_is_refused_not_guessed(
    rig: ExecRig,
) -> None:
    pid = await open_trade(rig)
    (rec,) = await rig.store.open_positions(TENANT)
    await rig.store.update_position(TENANT, rec.id, risk_amount=None)
    (rec,) = await rig.store.open_positions(TENANT)
    await rig.broker.close_position(pid)
    info = await rig.broker.close_info(pid)
    assert info is not None
    with pytest.raises(MissingRiskError):
        await OutcomeRecorder(rig.db, rig.clock, rig.ids).record(TENANT, rec, info)
