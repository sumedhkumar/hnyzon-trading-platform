"""FR-M1-10: NSE 09:15-15:30 IST, forex 24x5 (DST-correct), crypto 24x7, fail closed on gaps."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.data.errors import DataError
from app.data.market_hours import HolidayCalendar, MarketHours

IST = ZoneInfo("Asia/Kolkata")
H = HolidayCalendar(
    fixed_annual=("01-26",),
    years={
        2026: (frozenset({date(2026, 3, 3)}), True),
        2025: (frozenset(), False),
    },
)
M = MarketHours(H)


def utc(*a: int) -> datetime:
    return datetime(*a, tzinfo=UTC)


def ist(*a: int) -> datetime:
    return datetime(*a, tzinfo=IST)


def test_crypto_always_open() -> None:
    assert M.status("24x7", utc(2026, 1, 3, 3, 0)).open  # Saturday 03:00 UTC


@pytest.mark.parametrize(
    ("when", "open_"),
    [
        (ist(2026, 1, 5, 9, 14), False),  # Monday, before open
        (ist(2026, 1, 5, 9, 15), True),
        (ist(2026, 1, 5, 15, 29), True),
        (ist(2026, 1, 5, 15, 30), False),  # close is exclusive
        (ist(2026, 1, 3, 11, 0), False),  # Saturday
        (ist(2026, 1, 26, 11, 0), False),  # fixed-date national holiday (Monday)
        (ist(2026, 3, 3, 11, 0), False),  # listed holiday (Tuesday)
        (ist(2026, 3, 4, 11, 0), True),
    ],
)
@pytest.mark.parametrize("cal", ["nse_cash", "nse_fno"])
def test_nse(cal: str, when: datetime, open_: bool) -> None:
    assert M.status(cal, when).open is open_


def test_nse_reasons() -> None:
    assert M.status("nse_cash", ist(2026, 1, 26, 11)).reason == "exchange_holiday"
    assert M.status("nse_cash", ist(2026, 1, 5, 8)).reason == "outside_trading_hours"
    assert M.status("nse_cash", ist(2026, 1, 3, 11)).reason == "weekend"


def test_missing_holiday_year_fails_closed_with_named_reason() -> None:
    s = M.status("nse_cash", ist(2027, 1, 5, 11))  # a Tuesday inside hours, year not in file
    assert (s.open, s.reason) == (False, "holiday_calendar_missing:2027")


def test_unverified_year_is_open_but_flagged() -> None:
    s = M.status("nse_cash", ist(2025, 6, 2, 11))
    assert s.open and s.note == "holiday list for 2025 is unverified"
    assert M.status("nse_cash", ist(2026, 1, 5, 11)).note is None


@pytest.mark.parametrize(
    ("when", "open_"),
    [
        (utc(2026, 3, 1, 21, 59), False),  # Sunday, standard time: opens 22:00 UTC
        (utc(2026, 3, 1, 22, 0), True),
        (utc(2026, 3, 15, 20, 59), False),  # after US DST start the open moves to 21:00 UTC
        (utc(2026, 3, 15, 21, 0), True),
        (utc(2026, 3, 13, 20, 59), True),  # Friday, daylight time: closes 21:00 UTC
        (utc(2026, 3, 13, 21, 0), False),
        (utc(2026, 1, 9, 21, 59), True),  # Friday, standard time: closes 22:00 UTC
        (utc(2026, 1, 9, 22, 0), False),
        (utc(2026, 1, 10, 12, 0), False),  # Saturday
        (utc(2026, 1, 7, 3, 0), True),  # midweek night
    ],
)
def test_forex_week_is_dst_correct(when: datetime, open_: bool) -> None:
    assert M.status("forex_24x5", when).open is open_


def test_unknown_calendar_and_naive_time_fail_closed() -> None:
    with pytest.raises(DataError) as e:
        M.status("mars_exchange", utc(2026, 1, 5))
    assert e.value.missing_input == "market_calendar"
    with pytest.raises(ValueError):
        M.status("24x7", datetime(2026, 1, 5))


def test_next_open_skips_weekend_and_holiday() -> None:
    sat = ist(2026, 1, 3, 12, 0)
    assert M.next_open("nse_cash", sat) == ist(2026, 1, 5, 9, 15).astimezone(UTC)
    # Friday evening forex close -> Sunday open
    fri = utc(2026, 1, 9, 23, 0)
    assert M.next_open("forex_24x5", fri) == utc(2026, 1, 11, 22, 0)
    assert M.next_open("nse_cash", ist(2027, 1, 5, 9, 0), horizon_days=2) is None


def test_sessions() -> None:
    assert M.session("forex_24x5", utc(2026, 1, 7, 14, 0)) == "london_ny_overlap"
    assert M.session("forex_24x5", utc(2026, 1, 7, 9, 0)) == "london"
    assert M.session("forex_24x5", utc(2026, 1, 7, 18, 0)) == "new_york"
    assert M.session("forex_24x5", utc(2026, 1, 7, 2, 0)) == "asia"
    assert M.session("forex_24x5", utc(2026, 1, 7, 23, 0)) == "off_hours"
    assert M.session("nse_cash", ist(2026, 1, 5, 9, 5)) == "nse_pre_open"
    assert M.session("nse_cash", ist(2026, 1, 5, 12, 0)) == "nse_regular"
    assert M.session("nse_fno", ist(2026, 1, 5, 15, 10)) == "nse_closing"
    assert M.session("nse_cash", ist(2026, 1, 3, 12, 0)) == "closed"
    assert M.session("nse_cash", ist(2026, 1, 5, 20, 0)) == "closed"


def test_default_holiday_file_loads_and_covers_2026() -> None:
    cal = HolidayCalendar.from_yaml()
    assert cal.lookup(date(2026, 8, 15)) == (True, True, False)
    assert cal.lookup(date(2031, 8, 15)) == (False, False, False)
    assert MarketHours().status("nse_cash", ist(2026, 8, 17, 11)).open  # Monday, not a holiday


def test_lookup_timedelta_sanity() -> None:
    # the 1-minute scan must not skip the open minute
    start = ist(2026, 1, 5, 9, 14, 30)
    assert M.next_open("nse_cash", start) == ist(2026, 1, 5, 9, 15).astimezone(UTC) + timedelta(0)
