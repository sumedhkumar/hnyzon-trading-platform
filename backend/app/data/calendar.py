"""Economic calendar + news blackout (FR-M1-07).

Two failure policies live side by side and must not be confused:
* the BLACKOUT filter fails OPEN when the feed is down (trading is not blocked), but says so in
  ``BlackoutResult.note`` and ``CalendarWindow.feed_ok=False`` so it is visible downstream;
* RISK-LIMIT inputs (prices, spread, ATR, positions) fail CLOSED: see app.data.health.
The weekly feed shape (FairEconomy / Forex Factory JSON) was live-verified on 2026-10-25 (95 events parsed);
the next-week file only exists late in the week, so a 404 there is normal.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import httpx
import yaml

from app.core.instruments import InstrumentMaster
from app.core.interfaces import Clock
from app.core.models import CalendarEvent, CalendarWindow, Impact
from app.data.errors import DataError
from app.data.http import make_client, raise_for_status
from app.data.providers.base import LIVE_TICK_TOLERANCE, resolve_as_of
from app.data.resilience import ResilientCall

_RANK = {Impact.LOW: 0, Impact.MEDIUM: 1, Impact.HIGH: 2}
DEFAULT_FEED_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"


@runtime_checkable
class CalendarProvider(Protocol):
    name: str

    async def events(
        self, start: datetime, end: datetime, *, as_of: datetime | None = None
    ) -> list[CalendarEvent]: ...


def parse_impact(value: object) -> Impact | None:
    text = str(value).strip().lower()
    return {"high": Impact.HIGH, "medium": Impact.MEDIUM, "low": Impact.LOW}.get(text)


def _figure(value: object) -> str | None:
    text = str(value or "").strip()[:40]
    return text or None


def parse_feed(rows: Any) -> list[CalendarEvent]:
    """FairEconomy-style rows: {title, country(=currency), date(ISO+offset), impact, forecast, previous}."""
    if not isinstance(rows, list):
        raise DataError("calendar: unexpected payload", missing_input="calendar_feed")
    out: list[CalendarEvent] = []
    for r in rows:
        impact = parse_impact(r.get("impact"))
        if impact is None:  # "Holiday" / unknown rows carry no tradable-event meaning
            continue
        try:
            when = datetime.fromisoformat(str(r["date"]).replace("Z", "+00:00"))
        except (KeyError, ValueError):
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        out.append(
            CalendarEvent(
                time=when.astimezone(UTC),
                currency=str(r.get("country", "")).upper(),
                title=str(r.get("title", "")).strip()[:200],
                impact=impact,
                forecast=_figure(r.get("forecast")),
                previous=_figure(r.get("previous")),
            )
        )
    return sorted(out, key=lambda e: e.time)


class WeeklyJsonCalendar:
    name = "weekly_json"

    def __init__(
        self,
        clock: Clock,
        *,
        url: str = DEFAULT_FEED_URL,
        transport: httpx.AsyncBaseTransport | None = None,
        resilient: ResilientCall | None = None,
    ) -> None:
        self._clock = clock
        self._url = url
        self._client = make_client(transport=transport)
        self._rc = resilient or ResilientCall(self.name, clock)
        self.last_stale = False

    async def events(
        self, start: datetime, end: datetime, *, as_of: datetime | None = None
    ) -> list[CalendarEvent]:
        if as_of is not None and as_of < self._clock.now() - LIVE_TICK_TOLERANCE:
            raise DataError("weekly feed serves the current week only; use StaticCalendar for replay",
                            missing_input="historical_calendar")  # fmt: skip

        async def fetch() -> list[CalendarEvent]:
            response = await self._client.get(self._url)
            raise_for_status(response, what="calendar feed")
            return parse_feed(response.json())  # validated before it can be cached

        fetched = await self._rc.call("weekly", fetch, ttl=900.0)
        self.last_stale = fetched.stale
        return [e for e in fetched.value if start <= e.time <= end]

    async def aclose(self) -> None:
        await self._client.aclose()


class StaticCalendar:
    """Explicit event list: tests, backtest replay, and manual overrides (e.g. a central-bank day)."""

    name = "static_calendar"

    def __init__(self, events: Sequence[CalendarEvent]) -> None:
        self._events = sorted(events, key=lambda e: e.time)

    async def events(
        self, start: datetime, end: datetime, *, as_of: datetime | None = None
    ) -> list[CalendarEvent]:
        return [e for e in self._events if start <= e.time <= end]


def load_events(path: Path) -> list[CalendarEvent]:
    """User-maintained YAML: ``events: [{time: '2026-01-07T13:30:00Z', currency: USD, title: NFP, impact: high}]``."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return [
        CalendarEvent(
            time=datetime.fromisoformat(str(e["time"]).replace("Z", "+00:00")),
            currency=str(e["currency"]).upper(),
            title=str(e["title"]),
            impact=Impact(str(e["impact"]).lower()),
        )
        for e in (data.get("events") or [])
    ]


# ---------------------------------------------------------------------------------------------
class CalendarService:
    """Builds a CalendarWindow and NEVER raises for a down feed (blackout fails open, visibly)."""

    def __init__(self, provider: CalendarProvider, clock: Clock) -> None:
        self._provider = provider
        self._clock = clock

    async def window(
        self,
        *,
        as_of: datetime | None = None,
        lookback: timedelta = timedelta(hours=2),
        lookahead: timedelta = timedelta(hours=24),
    ) -> CalendarWindow:
        now = resolve_as_of(self._clock, as_of)
        start, end = now - lookback, now + lookahead
        try:
            events = await self._provider.events(start, end, as_of=as_of)
            note = (
                "served from stale cache" if getattr(self._provider, "last_stale", False) else None
            )
            return CalendarWindow(events=tuple(events), window_start=start, window_end=end,
                                  generated_at=now, feed_ok=True, note=note)  # fmt: skip
        except DataError as exc:
            return CalendarWindow(events=(), window_start=start, window_end=end, generated_at=now,
                                  feed_ok=False,
                                  note=f"calendar feed unavailable ({exc.code}); blackout failed OPEN")  # fmt: skip


def relevant_events(
    window: CalendarWindow,
    instrument: str,
    master: InstrumentMaster,
    *,
    min_impact: Impact = Impact.MEDIUM,
) -> list[CalendarEvent]:
    currencies = set(master.meta(master.normalize(instrument)).currencies)
    return [
        e for e in window.events
        if e.currency in currencies and _RANK[e.impact] >= _RANK[min_impact]
    ]  # fmt: skip


@dataclass(frozen=True)
class BlackoutResult:
    blocked: bool
    events: tuple[CalendarEvent, ...] = ()
    until: datetime | None = None
    feed_ok: bool = True
    note: str | None = None


def blackout(
    window: CalendarWindow,
    instrument: str,
    master: InstrumentMaster,
    *,
    now: datetime,
    before: timedelta = timedelta(minutes=30),
    after: timedelta = timedelta(minutes=15),
    min_impact: Impact = Impact.HIGH,
) -> BlackoutResult:
    """Blocked while any relevant event is within [event - before, event + after] (inclusive)."""
    if not window.feed_ok:
        return BlackoutResult(False, (), None, False, window.note)  # fail OPEN, but loudly
    active = tuple(
        e for e in relevant_events(window, instrument, master, min_impact=min_impact)
        if e.time - before <= now <= e.time + after
    )  # fmt: skip
    if not active:
        return BlackoutResult(False, (), None, True, window.note)
    return BlackoutResult(True, active, max(e.time for e in active) + after, True, window.note)
