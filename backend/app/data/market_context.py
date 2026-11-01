"""Market-wide context for the News and News calendar tabs and the Overview ticker.

This is display data for people: nothing here reaches the risk engine, and the instrument-specific news the analysts read
still comes from app.data.news. Headlines are attacker-controlled text, so they are sanitised exactly like the analyst feed and
links are limited to http(s). A feed that is down is reported (``failed_sources``, ``health``), never silently dropped.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.core.interfaces import Clock
from app.core.models import CalendarEvent, CalendarWindow, Impact
from app.data.news import HEADLINE_MAX_LEN, RawHeadline, RssNews, dedupe
from app.data.sanitizer import sanitize_untrusted

TOPICS = ("gold", "fx", "macro", "india")
CRITICAL_HEADLINE_AGE = timedelta(hours=6)
CRITICAL_EVENT_LOOKBACK = timedelta(hours=2)
CRITICAL_EVENT_LOOKAHEAD = timedelta(hours=24)
STALE_AFTER = timedelta(
    hours=12
)  # no headline newer than this => the feeds are alive but quiet or frozen
TICKER_LIMIT = 15

# What counts as critical in a headline: central banks and their decisions, the data prints that move every market, and shocks.
_CRITICAL = re.compile(
    r"\b(?:rate\s+(?:decision|hike|hikes|cut|cuts)|fed|fomc|ecb|boj|boe|rbi|powell|lagarde|cpi|nfp|non-?farm|payrolls|gdp"
    r"|war|sanctions?|trading\s+halt|halted|default|emergency|crash|recession|tariffs?|opec|intervention)\b",
    re.IGNORECASE,
)


def is_critical_headline(text: str) -> bool:
    return _CRITICAL.search(text) is not None


def safe_url(url: str | None) -> str | None:
    """Only web links are ever handed to the browser (a feed could carry javascript: or data: URLs)."""
    return url if url and url.lower().startswith(("http://", "https://")) else None


@dataclass(frozen=True)
class ContextHeadline:
    headline: str
    source: str
    topic: str
    published_at: datetime
    url: str | None
    critical: bool


@dataclass(frozen=True)
class ContextHeadlines:
    items: tuple[ContextHeadline, ...]
    failed_sources: tuple[str, ...]
    generated_at: datetime
    health: str  # fresh | stale | degraded | down | offline


class MarketContext:
    """Headlines across the market. ``rss=None`` is the offline mode (HNYZON_NEWS_SOURCE=static)."""

    def __init__(self, clock: Clock, rss: RssNews | None) -> None:
        self._clock = clock
        self._rss = rss

    async def headlines(
        self,
        *,
        topic: str | None = None,
        q: str | None = None,
        limit: int = 60,
        max_age: timedelta = timedelta(hours=48),
    ) -> ContextHeadlines:
        now = self._clock.now()
        if self._rss is None:
            return ContextHeadlines((), (), now, "offline")
        rows, failed, stale, tried = await self._rss.context()
        if tried and len(failed) == tried:
            return ContextHeadlines((), failed, now, "down")
        needle = (q or "").strip().lower()
        topic_of: dict[int, str] = {}
        fresh: list[RawHeadline] = []
        for feed, raw in rows:
            if raw.published_at > now or now - raw.published_at > max_age:
                continue
            if topic and feed.topic != topic:
                continue
            if needle and needle not in f"{raw.title} {raw.source}".lower():
                continue
            topic_of[id(raw)] = feed.topic
            fresh.append(raw)
        chosen = sorted(dedupe(fresh), key=lambda r: r.published_at, reverse=True)[:limit]
        items = tuple(_headline(r, topic_of[id(r)]) for r in chosen)
        newest = max((r.published_at for _, r in rows), default=None)
        if stale or newest is None or now - newest > STALE_AFTER:
            health = "stale"
        else:
            health = "degraded" if failed else "fresh"
        return ContextHeadlines(items, failed, now, health)


def _headline(raw: RawHeadline, topic: str) -> ContextHeadline:
    clean = sanitize_untrusted(
        raw.title, source=f"news:{raw.source}", max_len=HEADLINE_MAX_LEN
    ).content
    return ContextHeadline(
        clean, raw.source, topic, raw.published_at, safe_url(raw.url), is_critical_headline(clean)
    )


# ---- calendar ---------------------------------------------------------------------------------------------------------
def calendar_health(window: CalendarWindow, *, configured: bool) -> str:
    if not configured:
        return "offline"
    if not window.feed_ok:
        return "down"
    return "stale" if window.note else "healthy"


def filter_events(
    events: Sequence[CalendarEvent],
    *,
    impact: Impact | None,
    q: str | None,
    upcoming_from: datetime | None,
) -> list[CalendarEvent]:
    needle = (q or "").strip().lower()
    return [
        e for e in events
        if (impact is None or e.impact is impact)
        and (not needle or needle in f"{e.title} {e.currency}".lower())
        and (upcoming_from is None or e.time >= upcoming_from)
    ]  # fmt: skip


def in_blackout(events: Sequence[CalendarEvent], now: datetime) -> bool:
    """True while any high-impact event is inside the risk engine's default blackout span (30 min before, 15 after)."""
    return any(
        e.impact is Impact.HIGH
        and e.time - timedelta(minutes=30) <= now <= e.time + timedelta(minutes=15)
        for e in events
    )


def _figures(e: CalendarEvent) -> str:
    parts = [
        f"{label} {value}"
        for label, value in (("forecast", e.forecast), ("previous", e.previous))
        if value
    ]
    return f" ({', '.join(parts)})" if parts else ""


def critical_items(
    feed: ContextHeadlines, window: CalendarWindow, now: datetime
) -> list[dict[str, str | None]]:
    """Ticker rows: high-impact calendar events around now first (soonest first), then critical headlines (newest first)."""
    events = sorted(
        (
            e for e in window.events
            if e.impact is Impact.HIGH
            and now - CRITICAL_EVENT_LOOKBACK <= e.time <= now + CRITICAL_EVENT_LOOKAHEAD
        ),
        key=lambda e: e.time,
    )  # fmt: skip
    rows: list[dict[str, str | None]] = [
        {"kind": "calendar", "text": f"{e.currency} {e.title}{_figures(e)}", "source": "Economic calendar", "at": e.time.isoformat(), "url": None}
        for e in events
    ]  # fmt: skip
    rows += [
        {"kind": "news", "text": h.headline, "source": h.source, "at": h.published_at.isoformat(), "url": h.url}
        for h in feed.items
        if h.critical and now - h.published_at <= CRITICAL_HEADLINE_AGE
    ]  # fmt: skip
    return rows[:TICKER_LIMIT]
