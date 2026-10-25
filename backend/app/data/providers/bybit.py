"""Bybit v5 PUBLIC market data (no credentials needed): klines, tickers, instrument rules, funding.

Fixtures in tests/fixtures/bybit were recorded from the live public API on 2026-10-18.
Quirks (see docs/data-contracts.md): kline rows are NEWEST FIRST and the first row is the still-forming
bar; all numbers are strings; funding settles every 8h at 00/08/16 UTC (``fundingInterval`` minutes).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx

from app.core.enums import MarketType, Venue
from app.core.instruments import InstrumentMaster
from app.core.interfaces import Clock
from app.core.models import Candle, InstrumentSpec
from app.core.models.ops import Tick
from app.data.errors import DataError, ProviderConfigError, ProviderHTTPError
from app.data.http import get_json, make_client
from app.data.providers.base import (
    completed_only,
    last_n,
    require_live_tick,
    resolve_as_of,
)
from app.data.resilience import ResilientCall

MAINNET = "https://api.bybit.com"
TESTNET = "https://api-testnet.bybit.com"

_INTERVAL = {"M1": "1", "M3": "3", "M5": "5", "M15": "15", "M30": "30", "H1": "60", "H2": "120",
             "H4": "240", "H6": "360", "H12": "720", "D1": "D", "W1": "W"}  # fmt: skip
MAX_LIMIT = 1000


@dataclass(frozen=True)
class FundingInfo:
    rate: Decimal
    next_funding_time: datetime
    interval_minutes: int


def funding_window_active(
    now: datetime, next_funding_time: datetime, margin: timedelta = timedelta(minutes=5)
) -> bool:
    """True when ``now`` is within ``margin`` of a funding settlement (avoid opening just before)."""
    return abs((next_funding_time - now).total_seconds()) <= margin.total_seconds()


def _dec(value: Any, what: str) -> Decimal:
    try:
        return Decimal(str(value))
    except Exception as exc:  # decimal.InvalidOperation
        raise DataError(f"bybit: bad number for {what}: {value!r}", missing_input=what) from exc


def _payload(body: Any, what: str) -> dict[str, Any]:
    if not isinstance(body, dict) or body.get("retCode") != 0:
        code = body.get("retCode") if isinstance(body, dict) else "?"
        msg = body.get("retMsg") if isinstance(body, dict) else ""
        # 10006 = rate limit; everything else non-zero is a request/permission problem
        raise ProviderHTTPError(f"bybit {what}: retCode={code} {msg}", status=429 if code == 10006 else 400,
                                retryable=code == 10006)  # fmt: skip
    return body


class BybitProvider:
    name = "bybit"
    execution_grade = True

    def __init__(
        self,
        clock: Clock,
        *,
        base_url: str = MAINNET,
        category: str = "linear",
        master: InstrumentMaster | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        resilient: ResilientCall | None = None,
        cache_ttl: float = 20.0,
    ) -> None:
        self._clock = clock
        self._category = category
        self._master = master or InstrumentMaster.from_yaml()
        self._client = make_client(base_url=base_url, transport=transport)
        self._rc = resilient or ResilientCall(self.name, clock)
        self._ttl = cache_ttl
        self.is_testnet = base_url == TESTNET
        self.last_stale = False  # True when the last answer came from stale cache

    def _venue_symbol(self, symbol: str) -> str:
        canonical = self._master.normalize(symbol)
        return self._master.resolve(canonical, Venue.BYBIT).venue_symbol

    async def _get(
        self, path: str, params: dict[str, Any], what: str, ttl: float
    ) -> dict[str, Any]:
        key = f"{path}?{sorted(params.items())}"

        async def fetch() -> dict[str, Any]:
            return _payload(await get_json(self._client, path, params=params, what=what), what)

        fetched = await self._rc.call(key, fetch, ttl=ttl)
        self.last_stale = fetched.stale
        return fetched.value

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> Sequence[Candle]:
        if n < 1:
            raise ValueError("n must be >= 1")
        interval = _INTERVAL.get(timeframe.upper())
        if interval is None:
            raise ProviderConfigError(f"bybit: timeframe {timeframe!r} unsupported")
        limit_time = resolve_as_of(self._clock, as_of)
        params: dict[str, Any] = {
            "category": self._category,
            "symbol": self._venue_symbol(symbol),
            "interval": interval,
            "limit": min(MAX_LIMIT, n + 1),  # +1: the newest row is usually still forming
        }
        if as_of is not None:  # ask the exchange for history ending at/before as_of
            params["end"] = int(limit_time.timestamp() * 1000)
        body = await self._get("/v5/market/kline", params, "kline", self._ttl)
        rows = body["result"]["list"]
        candles = [
            Candle(
                time=datetime.fromtimestamp(int(r[0]) / 1000, UTC),
                open=_dec(r[1], "open"),
                high=_dec(r[2], "high"),
                low=_dec(r[3], "low"),
                close=_dec(r[4], "close"),
                volume=_dec(r[5], "volume"),
            )
            for r in rows
        ]
        return last_n(completed_only(candles, timeframe, limit_time), n)

    async def tick(self, symbol: str, *, as_of: datetime | None = None) -> Tick:
        require_live_tick(self._clock, as_of, self.name)
        canonical = self._master.normalize(symbol)
        params = {"category": self._category, "symbol": self._venue_symbol(symbol)}
        body = await self._get("/v5/market/tickers", params, "tickers", 2.0)
        items = body["result"]["list"]
        if not items:
            raise DataError(f"bybit: no ticker for {canonical}", missing_input="tick")
        t = items[0]
        return Tick(
            instrument=canonical,
            bid=_dec(t["bid1Price"], "bid"),
            ask=_dec(t["ask1Price"], "ask"),
            time=datetime.fromtimestamp(int(body["time"]) / 1000, UTC),
        )

    async def funding(self, symbol: str) -> FundingInfo:
        params = {"category": self._category, "symbol": self._venue_symbol(symbol)}
        body = await self._get("/v5/market/tickers", params, "tickers", 30.0)
        t = body["result"]["list"][0]
        spec = await self._raw_instrument(symbol)
        return FundingInfo(
            rate=_dec(t["fundingRate"], "fundingRate"),
            next_funding_time=datetime.fromtimestamp(int(t["nextFundingTime"]) / 1000, UTC),
            interval_minutes=int(spec.get("fundingInterval", 480)),
        )

    async def _raw_instrument(self, symbol: str) -> dict[str, Any]:
        params = {"category": self._category, "symbol": self._venue_symbol(symbol)}
        body = await self._get("/v5/market/instruments-info", params, "instruments-info", 3600.0)
        items = body["result"]["list"]
        if not items:
            raise DataError(f"bybit: unknown symbol {symbol}", missing_input="instrument_spec")
        item: dict[str, Any] = items[0]
        return item

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        """Exchange-authoritative contract rules (tick/qty step/limits/leverage)."""
        canonical = self._master.normalize(symbol)
        raw = await self._raw_instrument(symbol)
        if raw.get("status") != "Trading":
            raise DataError(
                f"bybit: {canonical} is not in Trading status ({raw.get('status')})",
                missing_input="instrument_status",
            )
        price, lot, lev = raw["priceFilter"], raw["lotSizeFilter"], raw["leverageFilter"]
        tick_size = _dec(price["tickSize"], "tickSize")
        return InstrumentSpec(
            canonical=canonical,
            venue=Venue.BYBIT,
            venue_symbol=raw["symbol"],
            market_type=MarketType.CRYPTO_PERP,
            tick_size=tick_size,
            tick_value=tick_size,  # linear USDT contract: 1 coin per contract
            lot_step=_dec(lot["qtyStep"], "qtyStep"),
            min_qty=_dec(lot["minOrderQty"], "minOrderQty"),
            max_qty=_dec(lot["maxOrderQty"], "maxOrderQty"),
            max_leverage=_dec(lev["maxLeverage"], "maxLeverage"),
            hours_calendar="24x7",
            currency=raw.get("quoteCoin", "USDT"),
        )

    async def aclose(self) -> None:
        await self._client.aclose()
