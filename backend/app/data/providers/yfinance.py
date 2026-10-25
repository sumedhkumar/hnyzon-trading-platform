"""Yahoo Finance via the optional ``yfinance`` package: RESEARCH ONLY, never for execution decisions.

``execution_grade = False`` makes SnapshotBuilder add the degraded reason ``research_only_source``,
which the risk engine (Module 3) treats as a veto for sizing. Yahoo data is delayed, unofficial and
rate limited; it exists for context and prototyping.
"""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import ModuleType
from typing import Any

from app.core.instruments import InstrumentMaster
from app.core.interfaces import Clock
from app.core.models import Candle, InstrumentSpec
from app.core.models.ops import Tick
from app.data.errors import DataError, ProviderConfigError
from app.data.providers.base import (
    completed_only,
    last_n,
    require_live_tick,
    resolve_as_of,
    timeframe_delta,
)

_INTERVAL = {
    "M1": "1m",
    "M5": "5m",
    "M15": "15m",
    "M30": "30m",
    "H1": "60m",
    "D1": "1d",
    "W1": "1wk",
}
YAHOO_TICKERS = {
    "XAUUSD": "GC=F",  # COMEX gold futures: spot gold is not on Yahoo, so this is a proxy
    "EURUSD": "EURUSD=X",
    "BTCUSDT": "BTC-USD",
    "ETHUSDT": "ETH-USD",
    "NSE:RELIANCE": "RELIANCE.NS",
    "NSE:NIFTY-FUT": "^NSEI",  # the index, not the future
}


def import_yfinance() -> ModuleType | None:
    try:
        return importlib.import_module("yfinance")
    except ImportError:
        return None


class YfinanceProvider:
    name = "yfinance"
    execution_grade = False
    delayed = True

    def __init__(
        self,
        clock: Clock,
        *,
        yf_module: ModuleType | None = None,
        master: InstrumentMaster | None = None,
    ) -> None:
        self._clock = clock
        self._yf = yf_module if yf_module is not None else import_yfinance()
        self._master = master or InstrumentMaster.from_yaml()

    @property
    def available(self) -> bool:
        return self._yf is not None

    def _ticker(self, symbol: str) -> str:
        canonical = self._master.normalize(symbol)
        try:
            return YAHOO_TICKERS[canonical]
        except KeyError:
            raise ProviderConfigError(
                f"yfinance: no Yahoo ticker mapped for {canonical}", missing_input=canonical
            ) from None

    async def _history(self, ticker: str, interval: str, start: datetime, end: datetime) -> Any:
        if self._yf is None:
            raise ProviderConfigError(
                "yfinance not installed (pip install yfinance)", missing_input="yfinance"
            )
        yf = self._yf

        def work() -> Any:
            return yf.Ticker(ticker).history(
                start=start, end=end, interval=interval, auto_adjust=False
            )

        return await asyncio.to_thread(work)

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> Sequence[Candle]:
        if n < 1:
            raise ValueError("n must be >= 1")
        interval = _INTERVAL.get(timeframe.upper())
        if interval is None:
            raise ProviderConfigError(f"yfinance: timeframe {timeframe!r} unsupported")
        limit = resolve_as_of(self._clock, as_of)
        span = timeframe_delta(timeframe) * (n * 3) + timedelta(days=5)
        frame = await self._history(self._ticker(symbol), interval, limit - span, limit)
        candles = [
            Candle(
                time=ts.to_pydatetime().astimezone(UTC)
                if hasattr(ts, "to_pydatetime")
                else ts.astimezone(UTC),
                open=Decimal(str(row["Open"])),
                high=Decimal(str(row["High"])),
                low=Decimal(str(row["Low"])),
                close=Decimal(str(row["Close"])),
                volume=Decimal(str(row.get("Volume", 0) if hasattr(row, "get") else row["Volume"])),
            )
            for ts, row in frame.iterrows()
            if all(str(row[k]) not in ("nan", "NaN") for k in ("Open", "High", "Low", "Close"))
        ]
        return last_n(completed_only(candles, timeframe, limit), n)

    async def tick(self, symbol: str, *, as_of: datetime | None = None) -> Tick:
        require_live_tick(self._clock, as_of, self.name)
        bars = await self.ohlcv(symbol, "M1", 1)
        if not bars:
            raise DataError("yfinance: no recent bar", missing_input="tick")
        c = bars[-1].close
        # Yahoo exposes no order book: a synthetic zero-width quote at the last close. Good enough
        # for context, and exactly why the source is not execution grade.
        return Tick(instrument=self._master.normalize(symbol), bid=c, ask=c, time=self._clock.now())

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        canonical = self._master.normalize(symbol)
        for venue in self._master.venues_for(canonical):
            return self._master.resolve(canonical, venue)
        raise DataError(f"no spec for {canonical}", missing_input=canonical)
