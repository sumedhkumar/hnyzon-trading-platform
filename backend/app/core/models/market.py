"""Data-layer outputs (PRD M1): typed, timestamped, with provenance."""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum

from app.core.enums import Provenance
from app.core.models.base import FrozenModel, Money, NonNegDecimal, PosDecimal, UtcDatetime


class Candle(FrozenModel):
    time: UtcDatetime
    open: PosDecimal
    high: PosDecimal
    low: PosDecimal
    close: PosDecimal
    volume: NonNegDecimal = Decimal(0)


class Indicator(FrozenModel):
    name: str
    value: Money
    provenance: Provenance = Provenance.LIVE


class MarketSnapshot(FrozenModel):
    """FR-M1-03/04. Renderable as a compact prompt block by app.data (Module 2)."""

    instrument: str
    timeframe: str
    generated_at: UtcDatetime
    source: str
    candles: tuple[Candle, ...] = ()
    indicators: tuple[Indicator, ...] = ()
    session: str | None = None
    spread: NonNegDecimal | None = None
    last_tick_at: UtcDatetime | None = None
    stale: bool = False
    degraded_reasons: tuple[str, ...] = ()
    provenance: Provenance = Provenance.LIVE

    def indicator(self, name: str) -> Money | None:
        for i in self.indicators:
            if i.name == name:
                return i.value
        return None


class NewsItem(FrozenModel):
    headline: str
    source: str
    published_at: UtcDatetime
    url: str | None = None
    sentiment: Money | None = None
    sanitized: bool = False  # FR-M1-11: set once the untrusted-text sanitizer ran


class NewsBundle(FrozenModel):
    items: tuple[NewsItem, ...] = ()
    generated_at: UtcDatetime
    source: str
    stale: bool = False
    aggregate_sentiment: Money | None = None  # mean of item sentiments, FR-M1-06
    failed_sources: tuple[str, ...] = ()  # feeds that errored; the bundle is partial if non-empty
    provenance: Provenance = Provenance.LIVE


class Impact(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class CalendarEvent(FrozenModel):
    time: UtcDatetime
    currency: str
    title: str
    impact: Impact
    forecast: str | None = None  # as published ("0.3%", "91.7"); display only, never parsed for decisions
    previous: str | None = None


class CalendarWindow(FrozenModel):
    events: tuple[CalendarEvent, ...] = ()
    window_start: UtcDatetime
    window_end: UtcDatetime
    generated_at: UtcDatetime
    feed_ok: bool = True  # False => blackout filter fails open WITH a note (FR-M1-07)
    note: str | None = None


class ChartContext(FrozenModel):
    available: bool = False
    screenshot_ref: str | None = None
    indicator_values: tuple[Indicator, ...] = ()
    generated_at: UtcDatetime | None = None
    note: str | None = None  # why it is unavailable / partial (visible to the judge and the UI)
    provenance: Provenance = Provenance.LIVE
