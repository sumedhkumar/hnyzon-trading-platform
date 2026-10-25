"""Offline demo market data that stays consistent across timeframes (the default ``HNYZON_DATA_PROVIDER=fake``).

``FakeProvider`` generates each timeframe from its own random series, which is fine for unit tests but means an M15 candle close and the
current quote disagree - the executor (correctly) refuses to trade a quote that moved too far from the signal price. The demo source
defines ONE price path sampled every 5 minutes and builds every candle and the quote from it:

* a candle's close is the path value at its close, its open is the previous close, its high/low are the extremes of the samples inside
  it plus a small deterministic wick;
* the quote at time ``t`` is the path value of the last sample completed by ``t``, so the quote equals the close of the candle that has
  just completed - exactly what a real feed does at a bar boundary.

It is deterministic (seeded), point-in-time (nothing after ``as_of`` is ever used) and NOT a market: it exists so the whole platform can
be run, demonstrated and tested without any account or network. Timeframes of M5 and above are supported.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from app.core.models import Candle
from app.core.models.ops import Tick
from app.data.errors import DataError
from app.data.providers.base import resolve_as_of, timeframe_delta
from app.data.providers.fake import _START_PRICE, ORIGIN, FakeProvider, _hash_int

SAMPLE_SECONDS = 300


class DemoProvider(FakeProvider):
    name = "demo"
    execution_grade = True

    def _path(self, canonical: str, j: int) -> int:
        """Path value (in ticks) completed at the end of sample ``j``."""
        base = int(Decimal(_START_PRICE.get(canonical, "100")) / self._spec(canonical).tick_size)
        return self._close_ticks(canonical, "M5", base, j)

    def _sample_index(self, moment: datetime) -> int:
        """Index of the last sample COMPLETED at or before ``moment``."""
        return int((moment - ORIGIN).total_seconds() // SAMPLE_SECONDS) - 1

    def _demo_bars(self, canonical: str, timeframe: str, limit: datetime, n: int) -> list[Candle]:
        step = timeframe_delta(timeframe)
        if step < timedelta(seconds=SAMPLE_SECONDS):
            raise DataError("demo data supports M5 and above", missing_input="timeframe")
        spec = self._spec(canonical)
        tick = spec.tick_size
        seconds = int(step.total_seconds())
        last_closed = int((limit - ORIGIN).total_seconds() // seconds) - 1
        base = int(Decimal(_START_PRICE.get(canonical, "100")) / tick)
        out: list[Candle] = []
        for i in range(max(0, last_closed - n + 1), last_closed + 1):
            opened = ORIGIN + timedelta(seconds=i * seconds)
            first = int((opened - ORIGIN).total_seconds() // SAMPLE_SECONDS)
            last = self._sample_index(opened + step)
            values = [self._path(canonical, j) for j in range(first - 1, last + 1)]
            open_t, close_t = values[0], values[-1]
            wick_h = _hash_int(self._seed, canonical, "h", i) % max(2, base // 500)
            wick_l = _hash_int(self._seed, canonical, "l", i) % max(2, base // 500)
            out.append(
                Candle(
                    time=opened,
                    open=max(1, open_t) * tick,
                    high=(max(values) + wick_h) * tick,
                    low=max(1, min(values) - wick_l) * tick,
                    close=max(1, close_t) * tick,
                    volume=Decimal(50 + _hash_int(self._seed, canonical, "v", i) % 450),
                )
            )
        return out

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> Sequence[Candle]:
        if n < 1:
            raise ValueError("n must be >= 1")
        return self._demo_bars(
            self._master.normalize(symbol), timeframe, resolve_as_of(self._clock, as_of), n
        )

    async def tick(self, symbol: str, *, as_of: datetime | None = None) -> Tick:
        limit = resolve_as_of(self._clock, as_of)
        canonical = self._master.normalize(symbol)
        spec = self._spec(canonical)
        mid = max(1, self._path(canonical, self._sample_index(limit))) * spec.tick_size
        half = spec.tick_size * 2
        return Tick(
            instrument=canonical, bid=max(spec.tick_size, mid - half), ask=mid + half, time=limit
        )
