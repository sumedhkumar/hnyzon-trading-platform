"""FR-M7-10: partial at +1R, break-even, ATR trailing - stops only ever tighten, one-shots fire once."""

from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.core.clock import FakeClock
from app.core.enums import Side, Venue
from app.core.instruments import InstrumentMaster
from app.core.models import InstrumentSpec
from app.execution.position_manager import (
    ManagementConfig,
    PositionManager,
    PositionState,
    plan_management,
    profit_r,
)
from app.platform.db.session import Database
from tests.exec_rig import TENANT, ExecRig

D = Decimal
SPEC: InstrumentSpec = InstrumentMaster.from_yaml().resolve("XAUUSD", Venue.MT5)


def long(
    price: str, *, sl: str | None = "1990", qty: str = "0.10", mgmt: dict | None = None
) -> PositionState:
    return PositionState(
        Side.BUY, D(qty), D("2000"), None if sl is None else D(sl), D("1990"), D(price), mgmt or {}
    )


def short(
    price: str, *, sl: str | None = "2010", qty: str = "0.10", mgmt: dict | None = None
) -> PositionState:
    return PositionState(
        Side.SELL, D(qty), D("2000"), None if sl is None else D(sl), D("2010"), D(price), mgmt or {}
    )


CFG = ManagementConfig()


# ---- planner --------------------------------------------------------------------------------------
def test_profit_r_is_signed_by_side() -> None:
    assert profit_r(long("2010")) == D(1) and profit_r(long("1995")) == D("-0.5")
    assert profit_r(short("1990")) == D(1) and profit_r(short("2005")) == D("-0.5")


def test_nothing_happens_below_one_r() -> None:
    assert plan_management(long("2009.9"), CFG, SPEC, None).empty


def test_at_plus_one_r_half_is_taken_and_the_stop_moves_past_entry() -> None:
    plan = plan_management(long("2010"), CFG, SPEC, None)
    assert plan.reduce_qty == D("0.05") and plan.new_sl == D("2000.02")
    assert plan.flags == {"partial": "done", "break_even": "done"}


def test_short_mirrors_long() -> None:
    plan = plan_management(short("1990"), CFG, SPEC, None)
    assert plan.reduce_qty == D("0.05") and plan.new_sl == D("1999.98")


def test_one_shots_never_repeat() -> None:
    state = long("2020", sl="2000.02", mgmt={"partial": "done", "break_even": "done"})
    assert plan_management(state, CFG, SPEC, None).empty


def test_a_position_too_small_to_split_skips_the_partial_and_remembers_it() -> None:
    plan = plan_management(long("2010", qty="0.01"), CFG, SPEC, None)
    assert plan.reduce_qty is None and plan.flags["partial"] == "skipped_min_qty"
    assert plan.new_sl == D("2000.02")  # break-even still applies
    assert plan_management(long("2010", qty="0.02"), CFG, SPEC, None).reduce_qty == D("0.01")


def test_partial_respects_the_lot_step() -> None:
    plan = plan_management(long("2010", qty="0.13"), CFG, SPEC, None)
    assert plan.reduce_qty == D("0.06")  # 0.065 floored to the 0.01 step


def test_break_even_waits_when_the_price_is_too_close_for_a_valid_stop() -> None:
    cfg = ManagementConfig(break_even_at_r=D("0.001"), break_even_buffer_ticks=5)
    plan = plan_management(
        long("2000.03"), cfg, SPEC, None
    )  # stop 2000.05 would sit above the price
    assert plan.new_sl is None and "break_even" not in plan.flags
    assert plan.notes and plan.notes[0].startswith("break_even_deferred")


def test_break_even_is_skipped_when_the_stop_is_already_tighter() -> None:
    plan = plan_management(long("2010", sl="2005"), CFG, SPEC, None)
    assert plan.new_sl is None and plan.flags["break_even"] == "already_tighter"


def test_trailing_ratchets_and_never_loosens() -> None:
    cfg = ManagementConfig(
        partial_at_r=None, break_even_at_r=None, trail_atr_mult=D(2), trail_start_r=D("1.5")
    )
    assert plan_management(long("2014"), cfg, SPEC, D(3)).empty  # +1.4R: not started
    up = plan_management(long("2020", sl="2000.02"), cfg, SPEC, D(3))
    assert up.new_sl == D("2014") and up.flags == {"trailing": "active"}  # 2020 - 2*3
    down = plan_management(
        long("2016", sl="2014"), cfg, SPEC, D(3)
    )  # price fell: 2010 would loosen
    assert down.empty


def test_short_trailing_mirrors_long() -> None:
    cfg = ManagementConfig(partial_at_r=None, break_even_at_r=None, trail_atr_mult=D(2))
    plan = plan_management(short("1980"), cfg, SPEC, D(3))
    assert plan.new_sl == D("1986")


def test_trailing_needs_an_atr() -> None:
    cfg = ManagementConfig(partial_at_r=None, break_even_at_r=None, trail_atr_mult=D(2))
    assert plan_management(long("2020"), cfg, SPEC, None).empty
    assert plan_management(long("2020"), cfg, SPEC, D(0)).empty


def test_degenerate_risk_distance_is_refused() -> None:
    state = PositionState(Side.BUY, D("0.1"), D("2000"), D("2000"), D("2000"), D("2010"))
    plan = plan_management(state, CFG, SPEC, None)
    assert plan.empty and plan.notes == ("no_risk_distance",)


@pytest.mark.parametrize(
    "kw",
    [
        {"partial_fraction": D(0)},
        {"partial_fraction": D(1)},
        {"break_even_buffer_ticks": -1},
        {"partial_at_r": D(0)},
        {"trail_atr_mult": D("-1")},
    ],
)
def test_invalid_config_is_rejected(kw: dict) -> None:
    with pytest.raises(ValueError):
        ManagementConfig(**kw)


# ---- invariants (property) ------------------------------------------------------------------------
@settings(max_examples=300, deadline=None)
@given(
    side=st.sampled_from([Side.BUY, Side.SELL]),
    move=st.integers(min_value=-1500, max_value=3000),  # price move in ticks (0.01)
    qty=st.integers(min_value=1, max_value=500),  # in lot steps
    atr=st.one_of(st.none(), st.integers(min_value=1, max_value=2000).map(lambda v: D(v) / 100)),
    sl_off=st.integers(min_value=-500, max_value=2000),
    be_done=st.booleans(),
    partial_done=st.booleans(),
)
def test_management_never_loosens_a_stop_or_breaks_quantity_rules(
    side: Side,
    move: int,
    qty: int,
    atr: Decimal | None,
    sl_off: int,
    be_done: bool,
    partial_done: bool,
) -> None:
    entry, risk = D("2000"), D("10")
    sign = 1 if side is Side.BUY else -1
    initial = entry - sign * risk
    price = entry + sign * D(move) / 100
    current_sl = initial + sign * D(max(sl_off, 0)) / 100
    mgmt: dict = {}
    if be_done:
        mgmt["break_even"] = "done"
    if partial_done:
        mgmt["partial"] = "done"
    state = PositionState(side, D(qty) / 100, entry, current_sl, initial, price, mgmt)
    cfg = ManagementConfig(trail_atr_mult=D("1.5"), trail_start_r=D("1.2"))
    plan = plan_management(state, cfg, SPEC, atr)
    if plan.new_sl is not None:
        assert (plan.new_sl > current_sl) if side is Side.BUY else (plan.new_sl < current_sl)
        assert (plan.new_sl < price) if side is Side.BUY else (plan.new_sl > price)
        assert plan.new_sl % SPEC.tick_size == 0
    if plan.reduce_qty is not None:
        assert plan.reduce_qty >= SPEC.min_qty and state.qty - plan.reduce_qty >= SPEC.min_qty
        assert plan.reduce_qty % SPEC.lot_step == 0
        assert not partial_done
    if be_done:
        assert plan.flags.get("break_even") is None


# ---- runner (real executor + paper broker) ----------------------------------------------------------
@pytest.fixture
async def rig(sqlite_db: Database, clock: FakeClock) -> ExecRig:
    return await ExecRig(sqlite_db, clock).setup()


def manager(rig: ExecRig, alerts: list[str], **kw) -> PositionManager:  # type: ignore[no-untyped-def]
    async def alert(msg: str) -> None:
        alerts.append(msg)

    return PositionManager(rig.store, rig.executor, rig.registry, rig.clock, alert=alert, **kw)


async def test_runner_takes_partial_and_moves_to_break_even_exactly_once(rig: ExecRig) -> None:
    res = await rig.executor.execute(await rig.request())
    alerts: list[str] = []
    mgr = manager(rig, alerts)
    quiet = await mgr.run_once(TENANT)
    assert quiet.managed == 1 and quiet.reduced == [] and quiet.stops_moved == []
    rig.feed.set("XAUUSD", "2009.50", "2009.80")  # entry 2000.31, stop 1991.75 => +1.07R
    report = await mgr.run_once(TENANT)
    pid = res.order.position_id  # type: ignore[union-attr]
    assert report.reduced == [pid] and report.stops_moved == [pid]
    (rec,) = await rig.store.open_positions(TENANT)
    assert rec.qty == D("0.05") and rec.sl == D("2000.33")
    assert rec.mgmt_state == {"initial_sl": "1991.75", "partial": "done", "break_even": "done"}
    (venue_pos,) = await rig.broker.positions()
    assert venue_pos.qty == D("0.05") and venue_pos.sl == D("2000.33")
    again = await mgr.run_once(TENANT)  # idempotent
    assert again.reduced == [] and again.stops_moved == [] and alerts == []
    assert rig.broker.calls.count("reduce_position") == 1


async def test_a_failed_stop_move_never_causes_a_second_partial(rig: ExecRig) -> None:
    await rig.executor.execute(await rig.request())
    rig.feed.set("XAUUSD", "2009.50", "2009.80")
    real = rig.broker.modify_stops

    async def broken(*a, **k):  # type: ignore[no-untyped-def]
        raise ConnectionError("down")

    rig.broker.modify_stops = broken  # type: ignore[method-assign]
    alerts: list[str] = []
    mgr = manager(rig, alerts)
    first = await mgr.run_once(TENANT)
    assert first.failed and len(alerts) == 1 and rig.broker.calls.count("reduce_position") == 1
    rig.broker.modify_stops = real  # type: ignore[method-assign]
    second = await mgr.run_once(TENANT)
    assert (
        second.stops_moved and rig.broker.calls.count("reduce_position") == 1
    )  # partial NOT repeated


async def test_runner_trails_with_atr_and_never_loosens(rig: ExecRig) -> None:
    await rig.executor.execute(await rig.request())

    async def atr(instrument: str) -> Decimal | None:
        return D("3")

    mgr = manager(
        rig,
        [],
        config=ManagementConfig(partial_at_r=None, break_even_at_r=None, trail_atr_mult=D(2)),
        atr=atr,
    )
    rig.feed.set("XAUUSD", "2015.00", "2015.30")
    await mgr.run_once(TENANT)
    (rec,) = await rig.store.open_positions(TENANT)
    assert rec.sl == D("2009.00")
    rig.feed.set("XAUUSD", "2012.00", "2012.30")  # retrace: stop stays
    await mgr.run_once(TENANT)
    (rec,) = await rig.store.open_positions(TENANT)
    assert rec.sl == D("2009.00")


async def test_stale_quotes_pause_management_instead_of_acting_on_old_prices(rig: ExecRig) -> None:
    await rig.executor.execute(await rig.request())
    rig.feed.set("XAUUSD", "2009.50", "2009.80")
    rig.feed.lag = 120.0
    report = await manager(rig, []).run_once(TENANT)
    assert report.skipped and report.reduced == [] and report.managed == 0


async def test_management_still_works_while_the_kill_switch_is_engaged(rig: ExecRig) -> None:
    await rig.executor.execute(await rig.request())
    await rig.ks.engage(TENANT, reason="drill", actor="user:1", scope="tenant")
    rig.feed.set("XAUUSD", "2009.50", "2009.80")
    report = await manager(rig, []).run_once(TENANT)
    assert report.reduced and report.stops_moved  # risk-reducing actions are always allowed
