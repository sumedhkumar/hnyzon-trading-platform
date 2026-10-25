"""Which data problems are BLOCKING for risk decisions (fail closed) vs merely worth noting.

Risk-limit inputs (prices, spread, ATR) must never be guessed. Module 3 calls ``assess`` and vetoes
when ``usable`` is False, naming the blocking reasons; the calendar, by contrast, fails open
(see app.data.calendar).
"""

from __future__ import annotations

from dataclasses import dataclass

from app.core.models import MarketSnapshot

BLOCKING_PREFIXES = (
    "research_only_source",
    "provider_served_stale_cache",
    "stale_bars",
    "stale_tick",
    "invalid_ohlc",
    "crossed_book",
    "tick_from_future",
    "outlier_vs_close",
    "outlier_bar",
    "tick_unavailable",
    "insufficient_history",
    "gap",
    "market_closed",
    "missing_indicator:atr14",
)


@dataclass(frozen=True)
class DataHealth:
    usable: bool
    blocking: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


def assess(snapshot: MarketSnapshot) -> DataHealth:
    blocking: list[str] = []
    warnings: list[str] = []
    if snapshot.stale:
        blocking.append("stale")
    if snapshot.spread is None:
        blocking.append("missing_spread")
    if (
        snapshot.indicator("atr14") is None
        and "missing_indicator:atr14" not in snapshot.degraded_reasons
    ):
        blocking.append("missing_indicator:atr14")
    for reason in snapshot.degraded_reasons:
        (blocking if reason.startswith(BLOCKING_PREFIXES) else warnings).append(reason)
    return DataHealth(not blocking, tuple(dict.fromkeys(blocking)), tuple(dict.fromkeys(warnings)))
