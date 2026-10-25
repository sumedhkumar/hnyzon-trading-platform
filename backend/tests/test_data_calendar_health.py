"""FR-M1-07: calendar + blackout (fails OPEN with a note) vs data health (fails CLOSED)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.core.clock import FakeClock
from app.core.instruments import InstrumentMaster
from app.core.models import CalendarEvent, Impact
from app.data.calendar import (
    CalendarService,
    StaticCalendar,
    WeeklyJsonCalendar,
    blackout,
    load_events,
    parse_feed,
    relevant_events,
)
from app.data.errors import DataError
from app.data.health import assess
from app.data.resilience import CircuitBreaker, ResilientCall
from tests import builders as b

NOW = datetime(2026, 1, 9, 13, 0, tzinfo=UTC)
M = InstrumentMaster.from_yaml()


def ev(
    minutes: int, currency: str = "USD", impact: Impact = Impact.HIGH, title: str = "NFP"
) -> CalendarEvent:
    return CalendarEvent(
        time=NOW + timedelta(minutes=minutes), currency=currency, title=title, impact=impact
    )


FEED = [
    {
        "title": "Non-Farm Employment Change",
        "country": "USD",
        "date": "2026-01-09T08:30:00-05:00",
        "impact": "High",
    },
    {
        "title": "Unemployment Rate",
        "country": "USD",
        "date": "2026-01-09T08:30:00-05:00",
        "impact": "Medium",
    },
    {
        "title": "German Factory Orders",
        "country": "EUR",
        "date": "2026-01-09T07:00:00+01:00",
        "impact": "Low",
    },
    {
        "title": "Bank Holiday",
        "country": "JPY",
        "date": "2026-01-09T00:00:00+09:00",
        "impact": "Holiday",
    },
    {"title": "No date row", "country": "USD", "impact": "High"},
    {"title": "Bad date", "country": "USD", "date": "not-a-date", "impact": "High"},
]


def test_parse_feed_converts_offsets_to_utc_and_skips_noise() -> None:
    events = parse_feed(FEED)
    assert [e.title for e in events] == [
        "German Factory Orders",
        "Non-Farm Employment Change",
        "Unemployment Rate",
    ]
    nfp = next(e for e in events if e.title.startswith("Non-Farm"))
    assert nfp.time == datetime(2026, 1, 9, 13, 30, tzinfo=UTC) and nfp.impact is Impact.HIGH
    with pytest.raises(DataError):
        parse_feed({"not": "a list"})


async def test_relevance_by_instrument_currency() -> None:
    win = await CalendarService(StaticCalendar([ev(30), ev(30, "EUR"), ev(45, "JPY"),
                                                ev(60, impact=Impact.LOW)]), FakeClock(NOW)).window()  # fmt: skip
    assert [e.currency for e in relevant_events(win, "XAUUSD", M)] == [
        "USD"
    ]  # gold -> USD, LOW dropped
    assert sorted(e.currency for e in relevant_events(win, "EURUSD", M)) == ["EUR", "USD"]
    assert relevant_events(win, "NSE:RELIANCE", M) == []  # INR-only: none of these apply
    assert len(relevant_events(win, "XAUUSD", M, min_impact=Impact.LOW)) == 2


@pytest.mark.parametrize(
    ("offset_min", "blocked"),
    [(-31, False), (-30, True), (0, True), (15, True), (16, False)],
)
async def test_blackout_window_boundaries_are_inclusive(offset_min: int, blocked: bool) -> None:
    # now = NOW; the event is `offset_min` minutes from now (negative => event in the past)
    win = await CalendarService(StaticCalendar([ev(-offset_min)]), FakeClock(NOW)).window()
    result = blackout(win, "XAUUSD", M, now=NOW)
    assert result.blocked is blocked
    if blocked:
        assert result.until == NOW - timedelta(minutes=offset_min) + timedelta(minutes=15)
        assert result.events[0].title == "NFP"


async def test_blackout_ignores_medium_by_default_and_other_currencies() -> None:
    win = await CalendarService(
        StaticCalendar([ev(5, impact=Impact.MEDIUM), ev(5, "EUR")]), FakeClock(NOW)
    ).window()
    assert blackout(win, "XAUUSD", M, now=NOW).blocked is False
    assert blackout(win, "XAUUSD", M, now=NOW, min_impact=Impact.MEDIUM).blocked is True
    assert blackout(win, "EURUSD", M, now=NOW).blocked is True


async def test_feed_down_blackout_fails_open_with_a_visible_note() -> None:
    class Down:
        name = "down"

        async def events(self, *a: object, **k: object) -> list[CalendarEvent]:
            raise DataError("boom", missing_input="calendar_feed")

    win = await CalendarService(Down(), FakeClock(NOW)).window()  # type: ignore[arg-type]
    assert win.feed_ok is False and win.events == () and "failed OPEN" in (win.note or "")
    result = blackout(win, "XAUUSD", M, now=NOW)
    assert (
        result.blocked is False and result.feed_ok is False and "failed OPEN" in (result.note or "")
    )


# ---- weekly feed adapter ----------------------------------------------------------------------
async def test_weekly_feed_adapter_caches_filters_and_serves_stale() -> None:
    clock = FakeClock(NOW)
    state = {"ok": True, "calls": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        if not state["ok"]:
            raise httpx.ConnectError("network cut")
        return httpx.Response(200, json=FEED)

    async def nosleep(_: float) -> None: ...

    cal = WeeklyJsonCalendar(
        clock, transport=httpx.MockTransport(handler),
        resilient=ResilientCall("cal", clock, retries=0, sleep=nosleep,
                                breaker=CircuitBreaker(clock, failure_threshold=9)),
    )  # fmt: skip
    svc = CalendarService(cal, clock)
    win = await svc.window()
    # the 06:00 UTC German release is outside the [now-2h, now+24h] window and is filtered out
    assert win.feed_ok and {e.title for e in win.events} == {
        "Non-Farm Employment Change", "Unemployment Rate"}  # fmt: skip
    await svc.window()
    assert state["calls"] == 1  # second call served from the TTL cache
    clock.advance(minutes=30)
    state["ok"] = False
    stale = await svc.window()
    assert stale.feed_ok and stale.note == "served from stale cache" and len(stale.events) == 2
    with pytest.raises(DataError):
        await cal.events(NOW, NOW, as_of=NOW - timedelta(days=2))
    await cal.aclose()


async def test_weekly_feed_with_garbage_payload_is_a_feed_outage() -> None:
    clock = FakeClock(NOW)
    cal = WeeklyJsonCalendar(clock, transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"oops": 1})),
                             resilient=ResilientCall("cal", clock, retries=0))  # fmt: skip
    win = await CalendarService(cal, clock).window()
    assert win.feed_ok is False and "calendar feed unavailable" in (win.note or "")


def test_load_events_yaml(tmp_path: Path) -> None:
    f = tmp_path / "events.yaml"
    f.write_text(
        "events:\n  - {time: '2026-01-09T13:30:00Z', currency: usd, title: NFP, impact: HIGH}\n"
    )
    (e,) = load_events(f)
    assert (e.currency, e.impact, e.time) == ("USD", Impact.HIGH, NOW + timedelta(minutes=30))
    empty = tmp_path / "e2.yaml"
    empty.write_text("events: []\n")
    assert load_events(empty) == []
    from app.data.calendar import load_events as le  # the bundled template is valid and empty

    assert le(Path(__file__).parents[1] / "app" / "data" / "data" / "calendar_static.yaml") == []


# ---- data health (fail CLOSED) ----------------------------------------------------------------
def test_clean_snapshot_is_usable() -> None:
    h = assess(b.snapshot())
    assert h.usable and h.blocking == () and h.warnings == ()


@pytest.mark.parametrize(
    ("kw", "blocker"),
    [
        ({"stale": True}, "stale"),
        ({"spread": None}, "missing_spread"),
        ({"indicators": ()}, "missing_indicator:atr14"),
        ({"degraded_reasons": ("research_only_source",)}, "research_only_source"),
        ({"degraded_reasons": ("gap:3 missing bars",)}, "gap:3 missing bars"),
        ({"degraded_reasons": ("stale_tick:300s old",)}, "stale_tick:300s old"),
        (
            {"degraded_reasons": ("tick_unavailable:historical_tick",)},
            "tick_unavailable:historical_tick",
        ),
        ({"degraded_reasons": ("market_closed:weekend",)}, "market_closed:weekend"),
    ],
)
def test_blocking_conditions_fail_closed_and_are_named(kw: dict, blocker: str) -> None:
    h = assess(b.snapshot(**kw))
    assert h.usable is False and blocker in h.blocking


def test_non_blocking_notes_are_warnings_only() -> None:
    h = assess(b.snapshot(degraded_reasons=("calendar_note:holiday list for 2026 is unverified",
                                            "missing_indicator:ema200")))  # fmt: skip
    assert h.usable is True and len(h.warnings) == 2 and h.blocking == ()
