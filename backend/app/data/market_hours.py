"""Market-hours awareness (FR-M1-10): 24x7 crypto, 24x5 forex, NSE cash/F&O with holidays.

Fail closed: an unknown calendar id, or a year missing from the holiday file, means CLOSED with
the reason named. Holiday data is operator-maintained (see data/holidays_nse.yaml) and an entry
marked ``verified: false`` is honoured but reported in ``OpenStatus.note``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from app.data.errors import DataError

IST = ZoneInfo("Asia/Kolkata")
NEW_YORK = ZoneInfo("America/New_York")
LONDON = ZoneInfo("Europe/London")
TOKYO = ZoneInfo("Asia/Tokyo")

DEFAULT_HOLIDAYS = Path(__file__).parent / "data" / "holidays_nse.yaml"
KNOWN_CALENDARS = ("24x7", "forex_24x5", "nse_cash", "nse_fno")


@dataclass(frozen=True)
class OpenStatus:
    open: bool
    reason: str
    note: str | None = None  # e.g. unverified holiday list


class HolidayCalendar:
    def __init__(
        self,
        fixed_annual: tuple[str, ...] = (),
        years: dict[int, tuple[frozenset[date], bool]] | None = None,
    ) -> None:
        self._fixed = frozenset(fixed_annual)  # "MM-DD"
        self._years = years or {}  # year -> (dates, verified)

    @classmethod
    def from_yaml(cls, path: Path = DEFAULT_HOLIDAYS) -> HolidayCalendar:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        years: dict[int, tuple[frozenset[date], bool]] = {}
        for year, body in (data.get("years") or {}).items():
            dates = frozenset(
                d if isinstance(d, date) else date.fromisoformat(str(d))
                for d in (body.get("dates") or [])
            )
            years[int(year)] = (dates, bool(body.get("verified", False)))
        return cls(tuple(data.get("fixed_annual") or ()), years)

    def lookup(self, d: date) -> tuple[bool, bool, bool]:
        """Return (is_holiday, year_covered, year_verified)."""
        entry = self._years.get(d.year)
        if entry is None:
            return False, False, False
        dates, verified = entry
        return (d in dates or d.strftime("%m-%d") in self._fixed), True, verified


class MarketHours:
    def __init__(self, holidays: HolidayCalendar | None = None) -> None:
        self._holidays = holidays or HolidayCalendar.from_yaml()

    def status(self, calendar_id: str, ts: datetime) -> OpenStatus:
        if ts.tzinfo is None:
            raise ValueError("timezone-aware datetime required")
        if calendar_id == "24x7":
            return OpenStatus(True, "always_open")
        if calendar_id == "forex_24x5":
            return self._forex(ts)
        if calendar_id in ("nse_cash", "nse_fno"):
            return self._nse(ts)
        raise DataError(f"unknown market calendar {calendar_id!r}", missing_input="market_calendar")

    def is_open(self, calendar_id: str, ts: datetime) -> bool:
        return self.status(calendar_id, ts).open

    @staticmethod
    def _forex(ts: datetime) -> OpenStatus:
        # Week runs Sunday 17:00 -> Friday 17:00 New York time (so DST-correct in UTC).
        ny = ts.astimezone(NEW_YORK)
        wd, t = ny.weekday(), ny.time()  # Mon=0 .. Sun=6
        if wd == 5:
            return OpenStatus(False, "weekend")
        if wd == 6 and t < time(17, 0):
            return OpenStatus(False, "weekend")
        if wd == 4 and t >= time(17, 0):
            return OpenStatus(False, "weekend")
        return OpenStatus(True, "forex_week")

    def _nse(self, ts: datetime) -> OpenStatus:
        local = ts.astimezone(IST)
        if local.weekday() >= 5:
            return OpenStatus(False, "weekend")
        is_holiday, covered, verified = self._holidays.lookup(local.date())
        if not covered:
            return OpenStatus(False, f"holiday_calendar_missing:{local.year}")
        note = None if verified else f"holiday list for {local.year} is unverified"
        if is_holiday:
            return OpenStatus(False, "exchange_holiday", note)
        if not (time(9, 15) <= local.time() < time(15, 30)):
            return OpenStatus(False, "outside_trading_hours", note)
        return OpenStatus(True, "nse_regular", note)

    def next_open(self, calendar_id: str, ts: datetime, horizon_days: int = 10) -> datetime | None:
        """First minute at/after ``ts`` when the market is open (None beyond the horizon)."""
        probe = ts.astimezone(UTC).replace(second=0, microsecond=0)
        end = probe + timedelta(days=horizon_days)
        while probe <= end:
            if self.status(calendar_id, probe).open:
                return probe
            probe += timedelta(minutes=1)
        return None

    @staticmethod
    def session(calendar_id: str, ts: datetime) -> str:
        """Human/LLM-facing session label."""
        if calendar_id in ("nse_cash", "nse_fno"):
            local = ts.astimezone(IST)
            if local.weekday() >= 5:
                return "closed"
            t = local.time()
            if time(9, 0) <= t < time(9, 15):
                return "nse_pre_open"
            if time(9, 15) <= t < time(15, 0):
                return "nse_regular"
            if time(15, 0) <= t < time(15, 30):
                return "nse_closing"
            return "closed"
        london = time(8, 0) <= ts.astimezone(LONDON).time() < time(16, 30)
        new_york = time(8, 0) <= ts.astimezone(NEW_YORK).time() < time(17, 0)
        tokyo = time(9, 0) <= ts.astimezone(TOKYO).time() < time(18, 0)
        if london and new_york:
            return "london_ny_overlap"
        if london:
            return "london"
        if new_york:
            return "new_york"
        if tokyo:
            return "asia"
        return "off_hours"
