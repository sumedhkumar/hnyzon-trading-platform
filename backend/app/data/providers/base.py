"""Shared provider plumbing: timeframes, point-in-time rules, look-ahead guard (FR-M1-01, FR-M9-03).

Contract every provider honours:
* ``ohlcv`` returns only COMPLETED bars: a bar opened at ``t`` with timeframe ``tf`` is included
  only if ``t + tf <= as_of`` (``as_of`` defaults to the clock's now). A forming bar contains the
  future of ``as_of``, so returning it would be look-ahead.
* ``tick`` can serve "now" only; asking a live feed for the past raises instead of leaking the
  present into history.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from app.core.interfaces import Clock, MarketDataProvider
from app.core.models import Candle, InstrumentSpec
from app.core.models.ops import Tick
from app.data.errors import DataError, LookAheadError

_TF_SECONDS = {
    "M1": 60, "M3": 180, "M5": 300, "M15": 900, "M30": 1800,
    "H1": 3600, "H2": 7200, "H4": 14400, "H6": 21600, "H12": 43200,
    "D1": 86400, "W1": 604800,
}  # fmt: skip

LIVE_TICK_TOLERANCE = timedelta(seconds=10)


def timeframe_delta(timeframe: str) -> timedelta:
    try:
        return timedelta(seconds=_TF_SECONDS[timeframe.upper()])
    except KeyError:
        raise DataError(f"unsupported timeframe {timeframe!r}", missing_input="timeframe") from None


def supported_timeframes() -> tuple[str, ...]:
    return tuple(_TF_SECONDS)


def resolve_as_of(clock: Clock, as_of: datetime | None) -> datetime:
    value = as_of if as_of is not None else clock.now()
    if value.tzinfo is None:
        raise ValueError("as_of must be timezone-aware")
    return value.astimezone(UTC)


def completed_only(candles: Sequence[Candle], timeframe: str, as_of: datetime) -> list[Candle]:
    """Ascending, de-duplicated, closed-before-``as_of`` bars."""
    tf = timeframe_delta(timeframe)
    unique = {c.time: c for c in candles if c.time + tf <= as_of}
    return [unique[t] for t in sorted(unique)]


def last_n(candles: Sequence[Candle], n: int) -> list[Candle]:
    if n < 1:
        raise ValueError("n must be >= 1")
    return list(candles[-n:])


def require_live_tick(clock: Clock, as_of: datetime | None, provider: str) -> None:
    if as_of is not None and as_of < clock.now() - LIVE_TICK_TOLERANCE:
        raise DataError(
            f"{provider} cannot serve historical ticks (as_of={as_of.isoformat()}); "
            "use a replay provider for backtests",
            missing_input="historical_tick",
        )


class PitGuardedProvider:
    """Wrap any provider and assert it never returns data newer than ``as_of`` (FR-M9-03).

    Used in replay/backtests, where a leaking provider silently inflates results.
    """

    def __init__(self, inner: MarketDataProvider) -> None:
        self._inner = inner
        self.name = f"pit({inner.name})"
        self.execution_grade = getattr(inner, "execution_grade", False)

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> Sequence[Candle]:
        candles = await self._inner.ohlcv(symbol, timeframe, n, as_of=as_of)
        if as_of is not None:
            tf = timeframe_delta(timeframe)
            limit = as_of.astimezone(UTC)
            for c in candles:
                if c.time + tf > limit:
                    raise LookAheadError(
                        f"{self._inner.name} returned bar {c.time.isoformat()} "
                        f"closing after as_of {limit.isoformat()}",
                        missing_input="point_in_time",
                    )
        return candles

    async def tick(self, symbol: str, *, as_of: datetime | None = None) -> Tick:
        tick = await self._inner.tick(symbol, as_of=as_of)
        if as_of is not None and tick.time > as_of.astimezone(UTC):
            raise LookAheadError(
                f"{self._inner.name} returned tick at {tick.time.isoformat()} after as_of",
                missing_input="point_in_time",
            )
        return tick

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        return await self._inner.instrument_spec(symbol)
