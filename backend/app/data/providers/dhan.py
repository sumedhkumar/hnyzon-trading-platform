"""DhanHQ v2 market data over httpx (no SDK in the data layer).

API shapes were taken from the official docs (dhanhq.co/docs/v2: historical-data, market-quote,
instruments) on 2026-10-18; the fixtures in tests/fixtures/dhan are DOC-DERIVED, NOT live-verified
(needs the user's credentials; see docs/data-contracts.md and scripts/live_smoke_dhan.py).

Quirks handled here:
* charts return PARALLEL ARRAYS with epoch-second timestamps; intraday window is capped at 90 days;
  intraday intervals are 1/5/15/25/60 only (no 30-minute bars).
* daily bars carry the exchange-midnight (IST) epoch, so a daily bar is only treated as complete
  one calendar day after it opens (conservative: no look-ahead).
* security ids come from the public scrip master CSV; equity = NSE_EQ/EQUITY, index futures =
  NSE_FNO/FUTIDX and need the nearest unexpired contract (rollover is automatic via ``expiry``).
* market-quote needs ``access-token`` AND ``client-id`` headers, 1 request/second, and returns a
  five-level depth; an empty book (all zeros) fails closed because a fabricated spread is unsafe.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.core.enums import Venue
from app.core.instruments import InstrumentMaster
from app.core.interfaces import Clock, KeyVault
from app.core.models import Candle, InstrumentSpec
from app.core.models.ops import Tick
from app.data.errors import DataError, ProviderConfigError, ProviderHTTPError
from app.data.http import make_client, raise_for_status
from app.data.providers.base import (
    completed_only,
    last_n,
    require_live_tick,
    resolve_as_of,
    timeframe_delta,
)
from app.data.resilience import ResilientCall

IST = ZoneInfo("Asia/Kolkata")
BASE_URL = "https://api.dhan.co/v2"
SCRIP_MASTER_URL = "https://images.dhan.co/api-data/api-scrip-master.csv"
SECRET_TOKEN = "dhan:access_token"  # noqa: S105 - vault key name, not a secret
SECRET_CLIENT = "dhan:client_id"  # noqa: S105 - vault key name, not a secret
MAX_INTRADAY_DAYS = 90
_INTRADAY = {
    "M1": "1",
    "M5": "5",
    "M15": "15",
    "H1": "60",
}  # M25 exists upstream but has no TF name

_SEGMENTS = {("NSE", "E"): "NSE_EQ", ("NSE", "D"): "NSE_FNO", ("BSE", "E"): "BSE_EQ",
             ("NSE", "C"): "NSE_CURRENCY", ("MCX", "M"): "MCX_COMM"}  # fmt: skip


@dataclass(frozen=True)
class DhanInstrument:
    security_id: str
    exchange_segment: str  # NSE_EQ, NSE_FNO, ...
    instrument: str  # EQUITY, FUTIDX, ...
    underlying: str
    trading_symbol: str
    lot_size: int
    tick_size: Decimal
    expiry: date | None


def _col(row: dict[str, str], *names: str) -> str:
    for n in names:
        if n in row and row[n] != "":
            return row[n].strip()
    return ""


class DhanScripMaster:
    """Parsed instrument list (compact or detailed CSV; both column spellings are accepted)."""

    def __init__(self, instruments: list[DhanInstrument]) -> None:
        self._all = instruments

    @classmethod
    def from_csv(cls, text: str) -> DhanScripMaster:
        out: list[DhanInstrument] = []
        for row in csv.DictReader(io.StringIO(text)):
            exch = _col(row, "EXCH_ID", "SEM_EXM_EXCH_ID")
            seg = _col(row, "SEGMENT", "SEM_SEGMENT")
            segment = _SEGMENTS.get((exch, seg))
            sid = _col(row, "SECURITY_ID", "SEM_SMST_SECURITY_ID")
            if segment is None or not sid:
                continue
            expiry_raw = _col(row, "SM_EXPIRY_DATE", "SEM_EXPIRY_DATE")
            expiry = None
            if expiry_raw and not expiry_raw.startswith("0001"):
                expiry = datetime.fromisoformat(expiry_raw.split(" ")[0]).date()
            symbol_name = _col(row, "SYMBOL_NAME", "SM_SYMBOL_NAME")
            underlying = (
                _col(row, "UNDERLYING_SYMBOL") or _col(row, "SEM_TRADING_SYMBOL").split("-")[0]
            )
            out.append(
                DhanInstrument(
                    security_id=sid,
                    exchange_segment=segment,
                    instrument=_col(row, "INSTRUMENT", "SEM_INSTRUMENT_NAME"),
                    underlying=underlying or symbol_name,
                    trading_symbol=_col(row, "SEM_TRADING_SYMBOL", "DISPLAY_NAME", "SYMBOL_NAME"),
                    lot_size=int(float(_col(row, "LOT_SIZE", "SEM_LOT_UNITS") or 1)),
                    tick_size=Decimal(_col(row, "TICK_SIZE", "SEM_TICK_SIZE") or "0.05"),
                    expiry=expiry,
                )
            )
        return cls(out)

    def resolve(self, venue_symbol: str, as_of: date) -> DhanInstrument:
        """Equity by ticker; ``<UNDERLYING>-FUT`` -> nearest unexpired index/stock future."""
        if venue_symbol.endswith("-FUT"):
            under = venue_symbol[: -len("-FUT")]
            futs = [
                i for i in self._all
                if i.underlying == under and i.instrument in ("FUTIDX", "FUTSTK")
                and i.expiry is not None and i.expiry >= as_of
            ]  # fmt: skip
            if not futs:
                raise DataError(
                    f"dhan: no unexpired future for {under}", missing_input=venue_symbol
                )
            return min(futs, key=lambda i: i.expiry or date.max)
        eq = [
            i for i in self._all
            if i.exchange_segment == "NSE_EQ" and i.instrument == "EQUITY"
            and venue_symbol in (i.underlying, i.trading_symbol)
        ]  # fmt: skip
        if not eq:
            raise DataError(f"dhan: unknown equity {venue_symbol}", missing_input=venue_symbol)
        return eq[0]


def _fmt_ist(ts: datetime) -> str:
    return ts.astimezone(IST).strftime("%Y-%m-%d %H:%M:%S")


def candles_from_arrays(body: dict[str, Any]) -> list[Candle]:
    keys = ("open", "high", "low", "close", "timestamp")
    if not all(isinstance(body.get(k), list) for k in keys):
        raise ProviderHTTPError("dhan: malformed chart response", status=502, retryable=True)
    n = len(body["timestamp"])
    if any(len(body[k]) != n for k in keys):
        raise ProviderHTTPError("dhan: chart arrays differ in length", status=502, retryable=True)
    vols = body.get("volume") or [0] * n
    return [
        Candle(
            time=datetime.fromtimestamp(int(body["timestamp"][i]), UTC),
            open=Decimal(str(body["open"][i])),
            high=Decimal(str(body["high"][i])),
            low=Decimal(str(body["low"][i])),
            close=Decimal(str(body["close"][i])),
            volume=Decimal(str(vols[i])),
        )
        for i in range(n)
    ]


class DhanProvider:
    name = "dhan"
    execution_grade = True

    def __init__(
        self,
        clock: Clock,
        vault: KeyVault,
        *,
        base_url: str = BASE_URL,
        master: InstrumentMaster | None = None,
        scrip_master: DhanScripMaster | None = None,
        scrip_master_url: str = SCRIP_MASTER_URL,
        transport: httpx.AsyncBaseTransport | None = None,
        resilient: ResilientCall | None = None,
    ) -> None:
        self._clock = clock
        self._vault = vault
        self._master = master or InstrumentMaster.from_yaml()
        self._scrip = scrip_master
        self._scrip_url = scrip_master_url
        self._client = make_client(base_url=base_url, transport=transport)
        self._rc = resilient or ResilientCall(self.name, clock)
        self.last_stale = False

    async def _headers(self) -> dict[str, str]:
        try:
            token = await self._vault.get_secret(SECRET_TOKEN)
            client_id = await self._vault.get_secret(SECRET_CLIENT)
        except KeyError:
            raise ProviderConfigError(
                "dhan credentials missing from the key vault", missing_input="dhan_credentials"
            ) from None
        return {"access-token": token, "client-id": client_id, "Content-Type": "application/json"}

    async def _post(
        self,
        path: str,
        body: dict[str, Any],
        what: str,
        ttl: float,
        parse: Callable[[Any], Any] = lambda x: x,
    ) -> Any:
        """POST + parse INSIDE the cached fetch: a malformed payload is retried, never cached."""
        key = f"{path}:{sorted(body.items())}"

        async def fetch() -> Any:
            response = await self._client.post(path, json=body, headers=await self._headers())
            raise_for_status(response, what=what)
            try:
                raw = response.json()
            except ValueError as exc:
                raise ProviderHTTPError(
                    f"{what}: invalid JSON", status=502, retryable=True
                ) from exc
            return parse(raw)

        fetched = await self._rc.call(key, fetch, ttl=ttl)
        self.last_stale = fetched.stale
        return fetched.value

    async def _scrip_master(self) -> DhanScripMaster:
        if self._scrip is None:

            async def fetch() -> str:
                r = await self._client.get(self._scrip_url)
                raise_for_status(r, what="dhan scrip master")
                return r.text

            text = await self._rc.call("scrip-master", fetch, ttl=12 * 3600)
            self._scrip = DhanScripMaster.from_csv(text.value)
        return self._scrip

    async def _instrument(self, symbol: str) -> tuple[str, DhanInstrument, InstrumentSpec]:
        canonical = self._master.normalize(symbol)
        spec = self._master.resolve(canonical, Venue.DHAN)
        inst = (await self._scrip_master()).resolve(spec.venue_symbol, self._clock.now().date())
        return canonical, inst, spec

    async def resolve_instrument(self, symbol: str) -> tuple[str, DhanInstrument, InstrumentSpec]:
        """(canonical, scrip-master row, spec) - shared with the broker adapter so ids never diverge."""
        return await self._instrument(symbol)

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> Sequence[Candle]:
        if n < 1:
            raise ValueError("n must be >= 1")
        tf_key = timeframe.upper()
        limit = resolve_as_of(self._clock, as_of)
        _, inst, _ = await self._instrument(symbol)
        tf = timeframe_delta(timeframe)
        base = {
            "securityId": inst.security_id,
            "exchangeSegment": inst.exchange_segment,
            "instrument": inst.instrument,
            "oi": False,
        }
        if tf_key == "D1":
            span = timedelta(days=int(n * 1.6) + 7)  # weekends/holidays margin
            body = {**base, "expiryCode": 0, "fromDate": (limit - span).astimezone(IST).date().isoformat(),
                    "toDate": (limit + timedelta(days=1)).astimezone(IST).date().isoformat()}  # fmt: skip
            candles = await self._post(
                "/charts/historical", body, "dhan daily", 60.0, candles_from_arrays
            )
        else:
            interval = _INTRADAY.get(tf_key)
            if interval is None:
                raise ProviderConfigError(f"dhan: intraday timeframe {timeframe!r} unsupported")
            span = timedelta(seconds=tf.total_seconds() * n * 4) + timedelta(days=3)
            if span > timedelta(days=MAX_INTRADAY_DAYS):
                raise ProviderConfigError(
                    f"dhan: {n} x {timeframe} exceeds the {MAX_INTRADAY_DAYS}-day intraday window"
                )
            body = {**base, "interval": interval, "fromDate": _fmt_ist(limit - span),
                    "toDate": _fmt_ist(limit)}  # fmt: skip
            candles = await self._post(
                "/charts/intraday", body, "dhan intraday", 15.0, candles_from_arrays
            )
        return last_n(completed_only(candles, timeframe, limit), n)

    async def tick(self, symbol: str, *, as_of: datetime | None = None) -> Tick:
        require_live_tick(self._clock, as_of, self.name)
        canonical, inst, _ = await self._instrument(symbol)
        body = {inst.exchange_segment: [int(inst.security_id)]}

        def parse_quote(payload: Any) -> dict[str, Any]:
            try:
                quote: dict[str, Any] = payload["data"][inst.exchange_segment][inst.security_id]
                quote["depth"]["buy"][0]["price"]
                quote["depth"]["sell"][0]["price"]
            except (KeyError, IndexError, TypeError) as exc:
                raise DataError("dhan: quote response malformed", missing_input="quote") from exc
            return quote

        quote = await self._post("/marketfeed/quote", body, "dhan quote", 1.5, parse_quote)
        best_bid = Decimal(str(quote["depth"]["buy"][0]["price"]))
        best_ask = Decimal(str(quote["depth"]["sell"][0]["price"]))
        if best_bid <= 0 or best_ask <= 0:
            raise DataError(
                f"dhan: empty order book for {canonical} (market closed or illiquid)",
                missing_input="quote_depth",
            )
        return Tick(instrument=canonical, bid=best_bid, ask=best_ask, time=self._trade_time(quote))

    def _trade_time(self, quote: dict[str, Any]) -> datetime:
        raw = str(quote.get("last_trade_time", ""))
        try:
            parsed = datetime.strptime(raw, "%d/%m/%Y %H:%M:%S").replace(tzinfo=IST)
        except ValueError:
            return self._clock.now()
        return self._clock.now() if parsed.year < 2000 else parsed.astimezone(UTC)

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        """Static master values overlaid with the exchange's current lot and tick size."""
        _, inst, spec = await self._instrument(symbol)
        lot = Decimal(inst.lot_size)
        update: dict[str, Any] = {"tick_size": inst.tick_size}
        if inst.instrument.startswith("FUT"):
            update.update(contract_multiplier=lot, tick_value=inst.tick_size * lot)
        else:
            update["tick_value"] = inst.tick_size
        return spec.model_copy(update=update)

    async def aclose(self) -> None:
        await self._client.aclose()
