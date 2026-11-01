"""News tab, News calendar tab and the Overview critical ticker: data layer and API, with mocked feeds."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.core.clock import FakeClock
from app.core.models import CalendarEvent, CalendarWindow, Impact
from app.data.calendar import CalendarService, StaticCalendar, WeeklyJsonCalendar, parse_feed
from app.data.market_context import (
    ContextHeadline,
    ContextHeadlines,
    MarketContext,
    critical_items,
    filter_events,
    in_blackout,
    is_critical_headline,
    safe_url,
)
from app.data.news import FeedSpec, RssNews, load_feeds
from app.data.resilience import ResilientCall
from app.platform.db.session import Database
from tests.pipe_rig import NOW as RIG_NOW
from tests.stack_rig import Rig, make_rig

NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)
FEEDS = [
    FeedSpec("gold_feed", "https://feeds.test/gold", "context", False, "gold"),
    FeedSpec("fx_feed", "https://feeds.test/fx", "context", False, "fx"),
    FeedSpec("macro_feed", "https://feeds.test/macro", "context", False, "macro"),
    FeedSpec(
        "plain_feed", "https://feeds.test/plain", "all", False
    ),  # no topic: never on the News tab
]


def rss(rows: list[tuple[str, int, str | None]]) -> str:
    body = "".join(
        f"<item><title>{title}</title><link>{link or ''}</link><pubDate>{format_datetime(NOW - timedelta(minutes=ago))}</pubDate></item>"
        for title, ago, link in rows
    )
    return (
        f'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>{body}</channel></rss>'
    )


def provider(clock: FakeClock, bodies: dict[str, str | int]) -> RssNews:
    """An RssNews over canned bodies keyed by host path; an int is an HTTP error status."""

    def handler(req: httpx.Request) -> httpx.Response:
        body = bodies.get(req.url.path.strip("/"), 404)
        return httpx.Response(body) if isinstance(body, int) else httpx.Response(200, text=body)

    rcs = {f.name: ResilientCall(f.name, clock, retries=0) for f in FEEDS}
    return RssNews(clock, feeds=FEEDS, transport=httpx.MockTransport(handler), resilient=rcs)


# ---- critical classification ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "critical"),
    [
        ("Gold set for steep weekly loss as rising oil prices bolster Fed rate hike bets", True),
        ("FOMC minutes show split on cuts", True),
        ("US CPI beats forecasts", True),
        ("Trading halt in major index futures", True),
        ("Powell speaks at 14:00", True),
        ("Gold edges higher in quiet trade", False),
        ("Warner Bros earnings preview", False),  # 'war' must be a whole word
        ("Federation of retailers meets", False),  # 'fed' must be a whole word
    ],
)
def test_critical_headline_keywords(text: str, critical: bool) -> None:
    assert is_critical_headline(text) is critical


def test_only_web_links_survive() -> None:
    assert safe_url("https://a.test/x") == "https://a.test/x"
    assert (
        safe_url("javascript:alert(1)") is None
        and safe_url("data:text/html,x") is None
        and safe_url(None) is None
    )


# ---- headlines ------------------------------------------------------------------------------------------------------------------
async def test_headlines_are_tagged_filtered_and_health_is_reported(clock: FakeClock) -> None:
    clock.set(NOW)
    ctx = MarketContext(
        clock,
        provider(
            clock,
            {
                "gold": rss(
                    [
                        ("Gold slips as Fed rate hike bets build", 30, "https://n.test/g1"),
                        ("Gold old story", 60 * 60, None),
                    ]
                ),
                "fx": 500,  # one feed down
                "macro": rss(
                    [
                        ("ECB holds rates", 10, "javascript:alert(1)"),
                        ("Quiet day ahead", 90, "https://n.test/m2"),
                    ]
                ),
                "plain": rss([("Not shown anywhere", 5, None)]),
            },
        ),
    )
    feed = await ctx.headlines()
    assert [h.headline for h in feed.items] == [
        "ECB holds rates",
        "Gold slips as Fed rate hike bets build",
        "Quiet day ahead",
    ]  # newest first, >48h dropped
    assert [h.topic for h in feed.items] == ["macro", "gold", "macro"]
    assert feed.failed_sources == ("fx_feed",) and feed.health == "degraded"
    by_title = {h.headline: h for h in feed.items}
    assert (
        by_title["Gold slips as Fed rate hike bets build"].critical
        and not by_title["Quiet day ahead"].critical
    )
    assert by_title["ECB holds rates"].url is None  # javascript: link removed

    only_gold = await ctx.headlines(topic="gold")
    assert [h.topic for h in only_gold.items] == ["gold"]
    searched = await ctx.headlines(q="ecb")
    assert [h.headline for h in searched.items] == ["ECB holds rates"]


async def test_all_feeds_down_and_static_mode(clock: FakeClock) -> None:
    clock.set(NOW)
    down = await MarketContext(clock, provider(clock, {})).headlines()
    assert (
        down.health == "down"
        and down.items == ()
        and set(down.failed_sources) == {"gold_feed", "fx_feed", "macro_feed"}
    )
    off = await MarketContext(clock, None).headlines()
    assert off.health == "offline" and off.items == ()


async def test_quiet_feeds_are_reported_stale(clock: FakeClock) -> None:
    clock.set(NOW)
    old = rss([("Gold drifts", 60 * 20, None)])  # alive, but nothing in 20 hours
    feed = await MarketContext(
        clock, provider(clock, {"gold": old, "fx": old, "macro": old})
    ).headlines()
    assert feed.health == "stale"


def test_the_shipped_feed_list_keeps_instrument_feeds_apart() -> None:
    feeds = load_feeds()
    topics = {f.topic for f in feeds if f.topic}
    assert {"gold", "fx", "macro", "india"} <= topics
    from app.core.enums import MarketType

    assert all(
        not f.applies("XAUUSD", MarketType.METAL) for f in feeds if f.market == "context"
    )  # News-tab-only feeds
    assert not next(f for f in feeds if f.name == "google_news").topic


# ---- calendar -------------------------------------------------------------------------------------------------------------------
def ev(
    minutes: int, impact: Impact = Impact.HIGH, title: str = "CPI y/y", **kw: Any
) -> CalendarEvent:
    return CalendarEvent(
        time=NOW + timedelta(minutes=minutes), currency="USD", title=title, impact=impact, **kw
    )


def test_parse_feed_keeps_forecast_and_previous() -> None:
    rows = [
        {
            "title": "CB Consumer Confidence",
            "country": "USD",
            "date": "2026-10-27T14:30:00-04:00",
            "impact": "Medium",
            "forecast": "81.2",
            "previous": "84.2",
        },
        {
            "title": "ADP Weekly",
            "country": "USD",
            "date": "2026-10-27T12:45:00-04:00",
            "impact": "Low",
            "forecast": "",
            "previous": "17.5K",
        },
    ]
    adp, cb = parse_feed(rows)
    assert (cb.forecast, cb.previous) == ("81.2", "84.2") and (adp.forecast, adp.previous) == (
        None,
        "17.5K",
    )


def test_filter_events_and_blackout() -> None:
    events = [
        ev(-120, Impact.LOW, "Chicago PMI"),
        ev(10, Impact.HIGH, "CPI y/y"),
        ev(300, Impact.MEDIUM, "Speech"),
    ]
    assert [
        e.title for e in filter_events(events, impact=Impact.HIGH, q=None, upcoming_from=None)
    ] == ["CPI y/y"]
    assert [e.title for e in filter_events(events, impact=None, q="pmi", upcoming_from=None)] == [
        "Chicago PMI"
    ]
    assert [e.title for e in filter_events(events, impact=None, q=None, upcoming_from=NOW)] == [
        "CPI y/y",
        "Speech",
    ]
    assert in_blackout(events, NOW)  # CPI is 10 minutes away
    assert not in_blackout([ev(10, Impact.MEDIUM)], NOW) and not in_blackout([ev(120)], NOW)


def test_critical_items_are_high_impact_events_then_fresh_critical_headlines() -> None:
    window = CalendarWindow(
        events=(ev(-180, title="Too old"), ev(-60, title="Just out", forecast="0.3%", previous="0.2%"), ev(30, Impact.MEDIUM, "Medium: skip"), ev(60 * 30, title="Too far")),
        window_start=NOW, window_end=NOW, generated_at=NOW,
    )  # fmt: skip

    def h(text: str, ago: int, critical: bool) -> ContextHeadline:
        return ContextHeadline(
            text, "Wire", "macro", NOW - timedelta(minutes=ago), "https://n.test/x", critical
        )

    feed = ContextHeadlines(
        (h("Fed hikes", 20, True), h("Gold quiet", 5, False), h("ECB surprise", 60 * 7, True)),
        (),
        NOW,
        "fresh",
    )
    rows = critical_items(feed, window, NOW)
    assert [r["kind"] for r in rows] == ["calendar", "news"]
    assert (
        rows[0]["text"] == "USD Just out (forecast 0.3%, previous 0.2%)"
        and rows[1]["text"] == "Fed hikes"
    )  # old/medium/far/quiet/6h+ are out


# ---- API ------------------------------------------------------------------------------------------------------------------------
@pytest.fixture
async def live_rig(sqlite_db: Database, tmp_path: Path) -> Any:
    async with make_rig(sqlite_db, tmp_path, news_source="live") as r:
        yield r


def _wire(rig: Rig, bodies: dict[str, str | int], events: list[CalendarEvent]) -> None:
    rig.clock.set(NOW)
    rig.stack.market_context = MarketContext(rig.clock, provider(rig.clock, bodies))
    rig.stack.calendar = CalendarService(StaticCalendar(events), rig.clock)


async def test_news_endpoints_serve_headlines_calendar_and_critical(live_rig: Rig) -> None:
    rig = live_rig
    _wire(
        rig,
        {
            "gold": rss([("Gold slips as Fed rate hike bets build", 30, "https://n.test/g1")]),
            "fx": rss([("EURUSD steady", 15, None)]),
            "macro": 500,
        },
        [
            ev(10, title="CPI y/y", forecast="0.3%", previous="0.2%"),
            ev(200, Impact.LOW, "Chicago PMI"),
        ],
    )
    news = await rig.get("/api/v1/news")
    assert (
        [i["topic"] for i in news["items"]] == ["fx", "gold"]
        and news["failed_sources"] == ["macro_feed"]
        and news["health"] == "degraded"
    )
    assert (
        news["items"][1]["critical"] is True
        and (await rig.get("/api/v1/news", topic="gold"))["items"][0]["topic"] == "gold"
    )
    cal = await rig.get("/api/v1/news/calendar")
    assert cal["health"] == "healthy" and cal["total"] == 2 and cal["blackout_active"] is True
    assert cal["events"][0] == {
        "time": (NOW + timedelta(minutes=10)).isoformat(),
        "currency": "USD",
        "impact": "high",
        "title": "CPI y/y",
        "forecast": "0.3%",
        "previous": "0.2%",
    }
    low = await rig.get("/api/v1/news/calendar", impact="low")
    assert (
        [e["title"] for e in low["events"]] == ["Chicago PMI"]
        and low["shown"] == 1
        and low["total"] == 2
        and low["blackout_active"] is True
    )  # filters never hide a blackout
    crit = await rig.get("/api/v1/news/critical")
    assert [(i["kind"], i["text"]) for i in crit["items"]] == [
        ("calendar", "USD CPI y/y (forecast 0.3%, previous 0.2%)"),
        ("news", "Gold slips as Fed rate hike bets build"),
    ]


async def test_bad_filters_are_rejected(live_rig: Rig) -> None:
    r1 = await live_rig.client.get("/api/v1/news", params={"topic": "crypto"})
    r2 = await live_rig.client.get("/api/v1/news/calendar", params={"impact": "huge"})
    assert r1.status_code == 422 and r2.status_code == 422


async def test_static_mode_is_labelled_offline_not_empty_and_healthy(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        news = await rig.get("/api/v1/news")
        cal = await rig.get("/api/v1/news/calendar")
        crit = await rig.get("/api/v1/news/critical")
    assert (
        news["health"] == "offline"
        and news["items"] == []
        and cal["health"] == "offline"
        and cal["events"] == []
        and crit["items"] == []
    )


async def test_a_dead_calendar_feed_says_so(live_rig: Rig) -> None:
    rig = live_rig
    rig.clock.set(RIG_NOW)
    dead = WeeklyJsonCalendar(
        rig.clock,
        transport=httpx.MockTransport(lambda r: httpx.Response(500)),
        resilient=ResilientCall("cal", rig.clock, retries=0),
    )
    rig.stack.calendar = CalendarService(dead, rig.clock)
    cal = await rig.get("/api/v1/news/calendar")
    assert cal["health"] == "down" and cal["events"] == [] and "unavailable" in cal["note"]
