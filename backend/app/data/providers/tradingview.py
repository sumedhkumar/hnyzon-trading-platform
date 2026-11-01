"""Candles and quotes read from the user's TradingView Desktop chart (``HNYZON_DATA_PROVIDER=tradingview``).

The bridge drives ONE visible chart, so every read points that chart at the symbol and timeframe, waits for it to
redraw, then reads the bars. Reads are serialised on a lock and cached for a few seconds so the Markets page's polling
cannot make the chart flicker between instruments. This is display-grade data (``execution_grade = False``): it is
never what a live order is sized or priced from.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from app.core.enums import Venue
from app.core.instruments import InstrumentMaster
from app.core.interfaces import Clock
from app.core.models import Candle, InstrumentSpec
from app.core.models.ops import Tick
from app.data.chart import McpToolClient
from app.data.errors import DataError, ProviderConfigError
from app.data.providers.base import (
    completed_only,
    last_n,
    require_live_tick,
    resolve_as_of,
    timeframe_delta,
)
from app.data.tradingview import tradingview_timeframe

# canonical symbol -> TradingView ticker; anything else is sent as its MT5 venue symbol
TV_SYMBOLS = {
    "XAUUSD": "OANDA:XAUUSD",
    "EURUSD": "OANDA:EURUSD",
    "BTCUSDT": "BINANCE:BTCUSDT",
    "ETHUSDT": "BINANCE:ETHUSDT",
}
CACHE_SECONDS = 5.0
SETTLE_SECONDS = 1.0


def _d(value: Any) -> Decimal:
    return Decimal(str(value))


class TradingViewProvider:
    name = "tradingview"
    execution_grade = False

    def __init__(
        self,
        clock: Clock,
        client: Callable[[], McpToolClient | None],
        *,
        master: InstrumentMaster | None = None,
        settle: float = SETTLE_SECONDS,
    ) -> None:
        self._clock = clock
        self._client = client
        self._master = master or InstrumentMaster.from_yaml()
        self._settle = settle
        self._lock = asyncio.Lock()
        self._cache: dict[tuple[str, str], tuple[float, list[Candle]]] = {}

    def _connected(self) -> McpToolClient:
        client = self._client()
        if client is None:
            raise ProviderConfigError(
                "TradingView is not connected (open TradingView Desktop and connect it in Setup)",
                missing_input="tradingview_bridge",
            )
        return client

    def _tv_symbol(self, canonical: str) -> str:
        return TV_SYMBOLS.get(canonical) or self._master.resolve(canonical, Venue.MT5).venue_symbol

    async def _call(self, name: str, args: dict[str, Any]) -> Any:
        result = await self._connected().call_tool(name, args)
        if result.is_error:
            raise DataError(f"tradingview {name} failed", missing_input="tradingview_bridge")
        return result.data

    async def _bars(self, canonical: str, timeframe: str, count: int) -> list[Candle]:
        tf = timeframe.upper()
        async with self._lock:
            hit = self._cache.get((canonical, tf))
            if hit and time.monotonic() - hit[0] < CACHE_SECONDS and len(hit[1]) >= count:
                return hit[1]
            await self._call("chart_set_symbol", {"symbol": self._tv_symbol(canonical)})
            await self._call("chart_set_timeframe", {"timeframe": tradingview_timeframe(tf)})
            await asyncio.sleep(self._settle)  # let the chart redraw before reading its bars
            data = await self._call("data_get_ohlcv", {"count": min(count + 1, 500)})
            rows = data.get("bars") if isinstance(data, dict) else None
            if not rows:
                raise DataError("tradingview returned no bars", missing_input="tradingview_bars")
            try:
                candles = [
                    Candle(
                        time=datetime.fromtimestamp(float(r["time"]), UTC),
                        open=_d(r["open"]), high=_d(r["high"]), low=_d(r["low"]), close=_d(r["close"]),
                        volume=_d(r.get("volume") or 0),
                    )
                    for r in rows
                ]  # fmt: skip
            except (KeyError, TypeError, ValueError) as exc:
                raise DataError(
                    f"tradingview bars malformed ({type(exc).__name__})",
                    missing_input="tradingview_bars",
                ) from None
            self._cache[(canonical, tf)] = (time.monotonic(), candles)
            return candles

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> Sequence[Candle]:
        if n < 1:
            raise ValueError("n must be >= 1")
        timeframe_delta(timeframe)  # validates
        limit = resolve_as_of(self._clock, as_of)
        canonical = self._master.normalize(symbol)
        candles = await self._bars(canonical, timeframe, n)
        return last_n(completed_only(candles, timeframe, limit), n)

    async def tick(self, symbol: str, *, as_of: datetime | None = None) -> Tick:
        require_live_tick(self._clock, as_of, self.name)
        canonical = self._master.normalize(symbol)
        async with self._lock:
            await self._call("chart_set_symbol", {"symbol": self._tv_symbol(canonical)})
            await asyncio.sleep(self._settle)
            quote = await self._call("quote_get", {})
        if not isinstance(quote, dict):
            raise DataError("tradingview returned no quote", missing_input="tradingview_quote")
        last = quote.get("last") or quote.get("close")
        bid, ask = quote.get("bid") or last, quote.get("ask") or last
        if not bid or not ask:
            raise DataError("tradingview has no price yet", missing_input="tradingview_quote")
        return Tick(
            instrument=canonical, bid=_d(bid), ask=_d(ask), time=self._clock.now().astimezone(UTC)
        )

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        return self._master.resolve(self._master.normalize(symbol), Venue.MT5)
