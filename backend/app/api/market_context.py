"""News, News calendar and the Overview critical ticker. Read-only display data: nothing here changes a decision or an order."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.common import stack_dep, stamp
from app.api.deps import tenant_id_dep
from app.composition import Stack
from app.core.models import CalendarWindow, Impact
from app.data.market_context import (
    TOPICS,
    ContextHeadlines,
    MarketContext,
    calendar_health,
    critical_items,
    filter_events,
    in_blackout,
)

router = APIRouter(prefix="/api/v1", tags=["market-context"])
WEEK = timedelta(days=8)  # the weekly feed is Sunday to Saturday; this covers it from any day


def _context(stack: Stack) -> MarketContext:
    return stack.market_context or MarketContext(stack.clock, None)


async def _window(stack: Stack, span: timedelta | None = None) -> CalendarWindow | None:
    """The calendar around now: the default 2h back / 24h ahead, or ``span`` each way (the whole week for the calendar tab)."""
    if stack.calendar is None:
        return None
    if span is None:
        return await stack.calendar.window()
    return await stack.calendar.window(lookback=span, lookahead=span)


def _news_payload(feed: ContextHeadlines) -> dict[str, Any]:
    return {
        "items": [
            {"headline": h.headline, "source": h.source, "topic": h.topic, "published_at": stamp(h.published_at), "url": h.url, "critical": h.critical}
            for h in feed.items
        ],
        "failed_sources": list(feed.failed_sources),
        "health": feed.health,
        "fetched_at": stamp(feed.generated_at),
        "topics": list(TOPICS),
    }  # fmt: skip


@router.get("/news")
async def news(
    topic: str | None = Query(default=None, max_length=16),
    q: str | None = Query(default=None, max_length=80),
    limit: int = Query(default=60, ge=1, le=200),
    stack: Stack = Depends(stack_dep),
    _tenant: uuid.UUID = Depends(tenant_id_dep),
) -> dict[str, Any]:
    """Market headlines across gold, FX, macro and India, newest first. ``health`` says whether to trust them."""
    if topic in ("", "all"):
        topic = None
    if topic is not None and topic not in TOPICS:
        raise HTTPException(status_code=422, detail=f"topic must be one of {list(TOPICS)}")
    return _news_payload(await _context(stack).headlines(topic=topic, q=q, limit=limit))


@router.get("/news/calendar")
async def news_calendar(
    impact: str | None = Query(default=None, max_length=8),
    q: str | None = Query(default=None, max_length=80),
    upcoming: bool = False,
    stack: Stack = Depends(stack_dep),
    _tenant: uuid.UUID = Depends(tenant_id_dep),
) -> dict[str, Any]:
    """This week's economic calendar. Filters only change what is listed; the blackout flag always looks at every event."""
    level = None
    if impact not in (None, "", "all"):
        try:
            level = Impact(str(impact).lower())
        except ValueError:
            raise HTTPException(
                status_code=422, detail="impact must be low, medium or high"
            ) from None
    now = stack.clock.now()
    window = await _window(stack, WEEK)
    configured = bool(stack.settings.calendar_feed_url) or stack.settings.news_source == "live"
    if window is None:
        window = CalendarWindow(window_start=now, window_end=now, generated_at=now)
        configured = False
    shown = filter_events(window.events, impact=level, q=q, upcoming_from=now if upcoming else None)
    return {
        "events": [
            {"time": stamp(e.time), "currency": e.currency, "impact": e.impact.value, "title": e.title, "forecast": e.forecast, "previous": e.previous}
            for e in shown
        ],
        "total": len(window.events),
        "shown": len(shown),
        "health": calendar_health(window, configured=configured),
        "note": window.note,
        "blackout_active": in_blackout(window.events, now),
        "checked_at": stamp(window.generated_at),
    }  # fmt: skip


@router.get("/news/critical")
async def news_critical(
    stack: Stack = Depends(stack_dep), _tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    """Only what matters right now, for the Overview ticker: high-impact releases around now and critical headlines."""
    now = stack.clock.now()
    feed = await _context(stack).headlines(limit=200)
    window = await _window(stack) or CalendarWindow(
        window_start=now, window_end=now, generated_at=now
    )
    return {
        "items": critical_items(feed, window, now),
        "checked_at": stamp(now),
        "health": feed.health,
    }
