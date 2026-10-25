"""FR-M7-09: trade profiles drive square-off (Dhan MIS mandatory) and maximum holding time."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import update

from app.core.clock import FakeClock
from app.core.enums import TradeProfile, Venue
from app.execution.squareoff import (
    OpenPosition,
    SquareOffService,
    plan_square_off,
    profile_from_column,
    session_end,
)
from app.platform.db import models as m
from app.platform.db.session import Database
from tests.exec_rig import STRATEGY, TENANT, ExecRig

UTC_ = UTC


def at(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=UTC)


def pos(
    profile: TradeProfile = TradeProfile.INTRADAY,
    *,
    calendar: str = "24x7",
    opened: datetime | None = None,
    product: str | None = None,
    venue: Venue = Venue.PAPER,
) -> OpenPosition:
    return OpenPosition(
        uuid.uuid4(),
        "p1",
        "b1",
        "X",
        venue,
        profile,
        opened or at(2026, 1, 5, 4, 0),
        calendar,
        product,
    )


# ---- session end ----------------------------------------------------------------------------------
def test_nse_session_ends_1530_ist_on_the_local_day() -> None:
    end = session_end("nse_cash", at(2026, 1, 5, 9, 0))  # 14:30 IST
    assert end == at(2026, 1, 5, 10, 0)  # 15:30 IST == 10:00 UTC
    assert session_end("nse_fno", at(2026, 1, 5, 21, 0)) == at(
        2026, 1, 6, 10, 0
    )  # 02:30 IST next day


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (
            at(2026, 1, 7, 12),
            at(2026, 1, 9, 22),
        ),  # Wed -> that Friday 17:00 NY (22:00 UTC in winter)
        (at(2026, 1, 9, 21), at(2026, 1, 9, 22)),  # Fri before the close
        (at(2026, 1, 9, 23), at(2026, 1, 9, 22)),  # Fri after the close -> the week that just ended
        (at(2026, 1, 10, 12), at(2026, 1, 9, 22)),  # Saturday
        (at(2026, 1, 11, 12), at(2026, 1, 9, 22)),  # Sunday before the 17:00 NY reopen
        (at(2026, 1, 11, 23), at(2026, 1, 16, 22)),  # Sunday after the reopen -> the new week
        (at(2026, 7, 8, 12), at(2026, 7, 10, 21)),  # summer: 17:00 NY == 21:00 UTC
    ],
)
def test_forex_week_close_is_friday_1700_new_york(now: datetime, expected: datetime) -> None:
    assert session_end("forex_24x5", now) == expected


def test_24x7_markets_have_no_session_end() -> None:
    assert session_end("24x7", at(2026, 1, 5)) is None


# ---- planner --------------------------------------------------------------------------------------
def test_intraday_nse_position_is_squared_off_15_minutes_before_the_close() -> None:
    p = pos(TradeProfile.INTRADAY, calendar="nse_cash", opened=at(2026, 1, 5, 4, 0))
    assert plan_square_off([p], at(2026, 1, 5, 9, 44)) == []  # 15:14 IST
    (a,) = plan_square_off([p], at(2026, 1, 5, 9, 45))  # 15:15 IST
    assert a.reason == "session_end" and a.due_at == at(2026, 1, 5, 9, 45)


def test_swing_nse_position_is_not_squared_off_at_the_close() -> None:
    p = pos(TradeProfile.SWING, calendar="nse_cash", opened=at(2026, 1, 5, 4, 0))
    assert plan_square_off([p], at(2026, 1, 5, 9, 59)) == []


def test_dhan_mis_is_mandatory_whatever_the_profile() -> None:
    p = pos(TradeProfile.SWING, calendar="nse_cash", product="MIS", venue=Venue.DHAN)
    (a,) = plan_square_off([p], at(2026, 1, 5, 9, 50))
    assert a.reason == "session_end"
    cnc = pos(TradeProfile.SWING, calendar="nse_cash", product="CNC", venue=Venue.DHAN)
    assert plan_square_off([cnc], at(2026, 1, 5, 9, 50)) == []


def test_lead_minutes_is_configurable() -> None:
    p = pos(TradeProfile.INTRADAY, calendar="nse_cash")
    assert plan_square_off([p], at(2026, 1, 5, 9, 31), lead_minutes=30) != []
    assert plan_square_off([p], at(2026, 1, 5, 9, 29), lead_minutes=30) == []


def test_max_hold_closes_at_the_exact_deadline() -> None:
    opened = at(2026, 1, 5, 8, 0)
    p = pos(TradeProfile.SCALP, opened=opened)  # 60 minutes, 24x7 => only the hold limit applies
    assert plan_square_off([p], opened + timedelta(minutes=59, seconds=59)) == []
    (a,) = plan_square_off([p], opened + timedelta(minutes=60))
    assert a.reason == "max_hold" and a.due_at == opened + timedelta(minutes=60)


def test_session_end_wins_over_max_hold_when_both_apply() -> None:
    p = pos(TradeProfile.SCALP, calendar="nse_cash", opened=at(2026, 1, 5, 4, 0))
    (a,) = plan_square_off([p], at(2026, 1, 5, 9, 50))
    assert a.reason == "session_end"


def test_forex_intraday_is_flat_before_the_weekend() -> None:
    p = pos(TradeProfile.INTRADAY, calendar="forex_24x5", opened=at(2026, 1, 9, 20, 0))
    (a,) = plan_square_off([p], at(2026, 1, 9, 21, 50))  # Fri 16:50 NY
    assert a.reason == "session_end"


def test_positional_crypto_is_left_alone_inside_its_hold_limit() -> None:
    p = pos(TradeProfile.POSITIONAL, opened=at(2026, 1, 1))
    assert plan_square_off([p], at(2026, 1, 20)) == []
    assert [a.reason for a in plan_square_off([p], at(2026, 2, 5))] == ["max_hold"]


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ("scalp", TradeProfile.SCALP),
        ("positional", TradeProfile.POSITIONAL),
        ("nonsense", TradeProfile.INTRADAY),
        ("", TradeProfile.INTRADAY),
        (None, TradeProfile.INTRADAY),
    ],
)
def test_profile_from_column_defaults_to_intraday(
    config: str | None, expected: TradeProfile
) -> None:
    assert profile_from_column(config) is expected


# ---- runner ---------------------------------------------------------------------------------------
@pytest.fixture
async def rig(sqlite_db: Database, clock: FakeClock) -> ExecRig:
    r = await ExecRig(sqlite_db, clock).setup()
    async with sqlite_db.session(TENANT) as s:
        await s.execute(update(m.Strategy).where(m.Strategy.id == STRATEGY).values(profile="scalp"))
    return r


def service(rig: ExecRig, alerts: list[str]) -> SquareOffService:
    async def alert(msg: str) -> None:
        alerts.append(msg)

    return SquareOffService(rig.store, rig.executor, rig.registry, rig.clock, alert=alert)


async def test_runner_closes_a_scalp_after_its_hold_limit_through_the_executor(
    rig: ExecRig,
) -> None:
    res = await rig.executor.execute(await rig.request())
    alerts: list[str] = []
    svc = service(rig, alerts)
    assert (await svc.run_once(TENANT)).closed == ()  # fresh position: nothing due
    rig.clock.advance(minutes=61)
    rig.feed.set("XAUUSD", "2000.00", "2000.30")
    report = await svc.run_once(TENANT)
    assert report.clean and report.closed == (res.order.position_id,)  # type: ignore[union-attr]
    assert await rig.store.open_positions(TENANT) == []
    assert "close_position" in rig.broker.calls and alerts == []


async def test_a_failed_exit_is_reported_and_retried_not_swallowed(rig: ExecRig) -> None:
    await rig.executor.execute(await rig.request())
    rig.clock.advance(minutes=61)
    real = rig.broker.close_position

    async def broken(position_id: str):  # type: ignore[no-untyped-def]
        raise ConnectionError("venue down")

    rig.broker.close_position = broken  # type: ignore[method-assign]
    alerts: list[str] = []
    svc = service(rig, alerts)
    report = await svc.run_once(TENANT)
    assert not report.clean and report.closed == () and len(alerts) == 1
    assert len(await rig.store.open_positions(TENANT)) == 1  # still open: the next run retries
    rig.broker.close_position = real  # type: ignore[method-assign]
    assert (await svc.run_once(TENANT)).clean
    assert await rig.store.open_positions(TENANT) == []


async def test_runner_ignores_positions_whose_venue_has_no_adapter(rig: ExecRig) -> None:
    from app.brokers.registry import BrokerRegistry

    await rig.executor.execute(await rig.request())
    rig.clock.advance(minutes=61)
    svc = SquareOffService(rig.store, rig.executor, BrokerRegistry(), rig.clock)
    assert (await svc.run_once(TENANT)).closed == ()


async def test_unknown_calendar_falls_back_to_the_hold_limit_only(rig: ExecRig) -> None:
    await rig.executor.execute(await rig.request())
    rig.clock.advance(minutes=30)

    async def no_spec(symbol: str):  # type: ignore[no-untyped-def]
        raise ConnectionError("spec unavailable")

    rig.broker.instrument_spec = no_spec  # type: ignore[method-assign]
    assert (await service(rig, []).run_once(TENANT)).closed == ()  # 30 min < 60 min scalp limit


async def test_a_failed_exit_without_an_alert_hook_is_still_reported(rig: ExecRig) -> None:
    await rig.executor.execute(await rig.request())
    rig.clock.advance(minutes=61)

    async def broken(position_id: str):  # type: ignore[no-untyped-def]
        raise ConnectionError("venue down")

    rig.broker.close_position = broken  # type: ignore[method-assign]
    report = await SquareOffService(rig.store, rig.executor, rig.registry, rig.clock).run_once(
        TENANT
    )
    assert not report.clean and report.failed[0][1] == "ConnectionError"
