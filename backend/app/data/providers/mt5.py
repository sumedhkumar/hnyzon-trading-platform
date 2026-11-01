"""MetaTrader 5 market data. Windows-only SDK, imported lazily so Linux CI never needs it.

Quirks (docs/data-contracts.md): the terminal reports bar and tick times in BROKER SERVER TIME
encoded as if it were UTC, so every timestamp is shifted by ``server_offset``; symbols carry broker
suffixes (``XAUUSDm``, ``XAUUSD.pro``); the API is not thread-safe, so calls are serialised on one lock
and run in a worker thread. The terminal must be running and logged in.
"""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import ModuleType
from typing import Any, TypeVar

from app.core.enums import Venue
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

T = TypeVar("T")
_SUFFIXES = ("", ".m", "m", ".pro", ".r", ".raw", "#", ".ecn", ".std", ".c", "_i")


def import_mt5() -> ModuleType | None:
    """Return the SDK module, or None when unavailable (non-Windows, not installed)."""
    try:
        return importlib.import_module("MetaTrader5")
    except ImportError:
        return None


def _d(value: Any) -> Decimal:
    return Decimal(str(value))


class Mt5Provider:
    name = "mt5"
    execution_grade = True

    def __init__(
        self,
        clock: Clock,
        *,
        mt5_module: ModuleType | None = None,
        master: InstrumentMaster | None = None,
        server_offset: timedelta = timedelta(0),
        init_kwargs: dict[str, Any] | None = None,
        auto_offset: bool = False,
    ) -> None:
        self._clock = clock
        self._auto_offset = auto_offset  # detect the server-time offset from the first fresh tick
        self._mt5 = mt5_module if mt5_module is not None else import_mt5()
        self._master = master or InstrumentMaster.from_yaml()
        self.server_offset = server_offset
        self._init_kwargs = init_kwargs or {}
        self._lock = asyncio.Lock()
        self._ready = False
        self._symbols: dict[str, str] = {}

    @property
    def available(self) -> bool:
        return self._mt5 is not None

    async def _run(self, fn: Callable[[], T]) -> T:
        if self._mt5 is None:
            raise ProviderConfigError(
                "MetaTrader5 SDK not available (Windows only: pip install metatrader5)",
                missing_input="mt5_sdk",
            )
        async with self._lock:
            return await asyncio.to_thread(fn)

    def _ensure_ready(self) -> None:
        assert self._mt5 is not None
        if not self._ready:
            if not self._mt5.initialize(**self._init_kwargs):
                raise DataError(
                    f"mt5 initialize failed: {self._mt5.last_error()}", missing_input="mt5_terminal"
                )
            self._ready = True

    def _broker_symbol(self, venue_symbol: str) -> str:
        """Resolve broker suffixes against the terminal's symbol list; ambiguity fails closed."""
        if venue_symbol in self._symbols:
            return self._symbols[venue_symbol]
        assert self._mt5 is not None
        names = [s.name for s in (self._mt5.symbols_get() or [])]
        exact = [n for n in names if n == venue_symbol]
        candidates = exact or [
            n for n in names if n.upper() in {venue_symbol.upper() + s.upper() for s in _SUFFIXES}
        ]
        if len(candidates) != 1:
            raise ProviderConfigError(
                f"mt5: cannot resolve {venue_symbol!r} (candidates: {candidates or 'none'})",
                missing_input=f"mt5_symbol:{venue_symbol}",
            )
        chosen = str(candidates[0])
        self._mt5.symbol_select(chosen, True)
        self._symbols[venue_symbol] = chosen
        return chosen

    def _maybe_detect_offset(self, broker: str) -> None:
        """Runs in the worker thread. A stale tick (market closed) would give a wrong offset, so only a tick
        within 14 h of now is trusted; otherwise keep the current offset and try again on the next call."""
        if not self._auto_offset:
            return
        assert self._mt5 is not None
        tick = self._mt5.symbol_info_tick(broker)
        if tick is None:
            return
        diff = float(tick.time) - self._clock.now().timestamp()
        if abs(diff) <= 14 * 3600:
            self.server_offset = timedelta(seconds=round(diff / 1800) * 1800)
            self._auto_offset = False

    def _to_utc(self, server_epoch: int | float) -> datetime:
        return datetime.fromtimestamp(float(server_epoch), UTC) - self.server_offset

    async def detect_server_offset(self, symbol: str = "EURUSD") -> timedelta:
        """Estimate server-vs-UTC offset (rounded to 30 min) from a fresh tick; call once at start."""

        def work() -> timedelta:
            self._ensure_ready()
            assert self._mt5 is not None
            tick = self._mt5.symbol_info_tick(self._broker_symbol(symbol))
            if tick is None:
                raise DataError("mt5: no tick to detect offset", missing_input="mt5_tick")
            diff = float(tick.time) - self._clock.now().timestamp()
            return timedelta(seconds=round(diff / 1800) * 1800)

        self.server_offset = await self._run(work)
        return self.server_offset

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> Sequence[Candle]:
        if n < 1:
            raise ValueError("n must be >= 1")
        timeframe_delta(timeframe)  # validates
        limit = resolve_as_of(self._clock, as_of)
        spec = self._master.resolve(self._master.normalize(symbol), Venue.MT5)

        def work() -> list[Candle]:
            self._ensure_ready()
            assert self._mt5 is not None
            const = getattr(self._mt5, f"TIMEFRAME_{timeframe.upper()}", None)
            if const is None:
                raise ProviderConfigError(f"mt5: timeframe {timeframe!r} unsupported")
            broker = self._broker_symbol(spec.venue_symbol)
            self._maybe_detect_offset(broker)
            # +1 bar: the newest returned bar is the forming one; request in server-time-as-UTC
            date_from = (limit + self.server_offset).replace(tzinfo=UTC)
            rates = self._mt5.copy_rates_from(broker, const, date_from, n + 1)
            if rates is None:
                raise DataError(
                    f"mt5: no rates ({self._mt5.last_error()})", missing_input="mt5_rates"
                )
            return [
                Candle(
                    time=self._to_utc(r["time"]),
                    open=_d(r["open"]), high=_d(r["high"]), low=_d(r["low"]), close=_d(r["close"]),
                    volume=_d(r["tick_volume"]),
                )
                for r in rates
            ]  # fmt: skip

        return last_n(completed_only(await self._run(work), timeframe, limit), n)

    async def tick(self, symbol: str, *, as_of: datetime | None = None) -> Tick:
        require_live_tick(self._clock, as_of, self.name)
        canonical = self._master.normalize(symbol)
        spec = self._master.resolve(canonical, Venue.MT5)

        def work() -> Tick:
            self._ensure_ready()
            assert self._mt5 is not None
            t = self._mt5.symbol_info_tick(self._broker_symbol(spec.venue_symbol))
            if t is None or not t.bid or not t.ask:
                raise DataError("mt5: no quote (market closed?)", missing_input="mt5_tick")
            return Tick(
                instrument=canonical, bid=_d(t.bid), ask=_d(t.ask), time=self._to_utc(t.time)
            )

        return await self._run(work)

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        """Static master values overlaid with the terminal's live contract rules."""
        canonical = self._master.normalize(symbol)
        base = self._master.resolve(canonical, Venue.MT5)

        def work() -> InstrumentSpec:
            self._ensure_ready()
            assert self._mt5 is not None
            info = self._mt5.symbol_info(self._broker_symbol(base.venue_symbol))
            if info is None:
                raise DataError("mt5: symbol_info unavailable", missing_input="mt5_symbol_info")
            return base.model_copy(
                update={
                    "tick_size": _d(info.trade_tick_size),
                    "tick_value": _d(info.trade_tick_value),
                    "lot_step": _d(info.volume_step),
                    "min_qty": _d(info.volume_min),
                    "max_qty": _d(info.volume_max),
                    "contract_multiplier": _d(info.trade_contract_size),
                    "currency": str(info.currency_profit),
                }
            )

        return await self._run(work)

    async def shutdown(self) -> None:
        if self._mt5 is not None and self._ready:
            await self._run(self._mt5.shutdown)
            self._ready = False
