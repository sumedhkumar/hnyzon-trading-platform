"""Data-quality checks (FR-M1-12): gaps, stale bars/ticks, outliers, impossible values.

Pattern: reference-repos/tradingagents/tradingagents/dataflows/market_data_validator.py (the idea of a
deterministic verification step); re-implemented. Results become ``degraded_reasons`` on the snapshot
so risk (Module 3) can veto instead of trading on suspect data.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import Literal

from app.core.models import Candle
from app.core.models.ops import Tick
from app.data.market_hours import MarketHours
from app.data.providers.base import timeframe_delta

Severity = Literal["degraded", "stale"]
MAX_GAP_SAMPLES = 500


@dataclass(frozen=True)
class QualityIssue:
    code: str
    detail: str
    severity: Severity = "degraded"

    def render(self) -> str:
        return f"{self.code}:{self.detail}" if self.detail else self.code


def check_candles(
    candles: Sequence[Candle],
    timeframe: str,
    *,
    now: datetime,
    calendar_id: str,
    hours: MarketHours,
    atr: Decimal | None = None,
    min_bars: int = 30,
    outlier_atr_mult: Decimal = Decimal(10),
) -> list[QualityIssue]:
    issues: list[QualityIssue] = []
    tf = timeframe_delta(timeframe)
    if len(candles) < min_bars:
        issues.append(QualityIssue("insufficient_history", f"{len(candles)}<{min_bars} bars"))
    if not candles:
        return issues

    for c in candles:
        if c.high < c.low or c.high < max(c.open, c.close) or c.low > min(c.open, c.close):
            issues.append(QualityIssue("invalid_ohlc", c.time.isoformat()))
            break

    sampled = 0
    for prev, cur in pairwise(candles):
        missing = int((cur.time - prev.time) / tf) - 1
        if missing <= 0:
            continue
        expected_open = 0
        for k in range(1, missing + 1):
            if sampled >= MAX_GAP_SAMPLES:
                break
            sampled += 1
            if hours.status(calendar_id, prev.time + tf * k).open:
                expected_open += 1
        if expected_open:
            issues.append(
                QualityIssue("gap", f"{expected_open} missing bars after {prev.time.isoformat()}")
            )

    last = candles[-1]
    age = now - (last.time + tf)
    if hours.status(calendar_id, now).open and age > tf * 2 + timedelta(seconds=30):
        issues.append(QualityIssue("stale_bars", f"newest bar closed {age} ago", "stale"))

    if len(candles) >= 2 and atr is not None and atr > 0:
        jump = abs(last.close - candles[-2].close)
        if jump > atr * outlier_atr_mult:
            issues.append(QualityIssue("outlier_bar", f"close moved {jump} vs ATR {atr}"))
    return issues


def check_tick(
    tick: Tick,
    *,
    now: datetime,
    stale_after_seconds: int,
    market_open: bool,
    last_close: Decimal | None = None,
    atr: Decimal | None = None,
    outlier_atr_mult: Decimal = Decimal(10),
    max_future_skew: timedelta = timedelta(seconds=5),
) -> list[QualityIssue]:
    issues: list[QualityIssue] = []
    if tick.ask < tick.bid:
        issues.append(QualityIssue("crossed_book", f"bid {tick.bid} > ask {tick.ask}"))
    if tick.time > now + max_future_skew:
        issues.append(QualityIssue("tick_from_future", tick.time.isoformat()))
    age = (now - tick.time).total_seconds()
    if market_open and age > stale_after_seconds:
        issues.append(QualityIssue("stale_tick", f"{int(age)}s old", "stale"))
    if last_close is not None:
        mid = (tick.bid + tick.ask) / 2
        limit = atr * outlier_atr_mult if atr and atr > 0 else last_close * Decimal("0.05")
        if abs(mid - last_close) > limit:
            issues.append(QualityIssue("outlier_vs_close", f"mid {mid} vs close {last_close}"))
    return issues
