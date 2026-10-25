"""MT5 (fake SDK injected), yfinance (fake module injected) and the provider registry."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.clock import FakeClock
from app.core.enums import Venue
from app.core.interfaces import MarketDataProvider
from app.data.errors import DataError, ProviderConfigError
from app.data.providers.fake import FakeProvider
from app.data.providers.mt5 import Mt5Provider
from app.data.providers.registry import ProviderRegistry
from app.data.providers.yfinance import YAHOO_TICKERS, YfinanceProvider

NOW = datetime(2026, 1, 7, 12, 7, tzinfo=UTC)
SERVER_OFFSET = timedelta(hours=2)  # broker server runs on UTC+2


class FakeMt5:
    """Mimics the parts of the MetaTrader5 module we use, including server-time semantics."""

    TIMEFRAME_M15 = 15
    TIMEFRAME_H1 = 60

    def __init__(self, symbols: list[str], init_ok: bool = True) -> None:
        self._symbols = symbols
        self._init_ok = init_ok
        self.selected: list[str] = []
        self.date_from_seen: datetime | None = None
        self.calls = 0

    def initialize(self, **_: Any) -> bool:
        return self._init_ok

    def shutdown(self) -> None:
        self.selected.append("shutdown")

    def last_error(self) -> tuple[int, str]:
        return (-10005, "IPC timeout")

    def symbols_get(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name=n) for n in self._symbols]

    def symbol_select(self, name: str, enable: bool) -> bool:
        self.selected.append(name)
        return True

    def copy_rates_from(self, symbol: str, tf: int, date_from: datetime, count: int) -> list[dict]:
        self.calls += 1
        self.date_from_seen = date_from
        step = tf * 60
        end = int(date_from.timestamp())  # server-time-as-UTC epoch
        last_open = end - end % step  # the forming bar at date_from
        return [
            {"time": last_open - step * k, "open": 2000 + k, "high": 2002 + k, "low": 1998 + k,
             "close": 2001 + k, "tick_volume": 10 + k}
            for k in range(count - 1, -1, -1)
        ]  # fmt: skip

    def symbol_info_tick(self, symbol: str) -> SimpleNamespace | None:
        server_now = int((NOW + SERVER_OFFSET).timestamp()) - 40
        return SimpleNamespace(time=server_now, bid=2001.25, ask=2001.55)

    def symbol_info(self, symbol: str) -> SimpleNamespace | None:
        return SimpleNamespace(trade_tick_size=0.01, trade_tick_value=1.0, volume_step=0.01,
                               volume_min=0.01, volume_max=50.0, trade_contract_size=100.0,
                               currency_profit="USD")  # fmt: skip


def mt5_provider(fake: FakeMt5 | None, **kw: Any) -> Mt5Provider:
    return Mt5Provider(FakeClock(NOW), mt5_module=fake, server_offset=SERVER_OFFSET, **kw)  # type: ignore[arg-type]


async def test_mt5_bars_are_shifted_to_utc_and_exclude_the_forming_bar() -> None:
    fake = FakeMt5(["XAUUSDm", "EURUSDm"])
    p = mt5_provider(fake)
    assert isinstance(p, MarketDataProvider)
    bars = await p.ohlcv("XAUUSD", "M15", 5)
    assert len(bars) == 5
    assert bars[-1].time + timedelta(minutes=15) <= NOW
    assert all(b.time.utcoffset() == timedelta(0) for b in bars)
    # request was expressed in server time: now + offset
    assert fake.date_from_seen == (NOW + SERVER_OFFSET).replace(tzinfo=UTC)
    assert "XAUUSDm" in fake.selected  # symbol was resolved and enabled
    assert bars[-1].time == datetime(
        2026, 1, 7, 11, 45, tzinfo=UTC
    )  # 12:07 -> last closed 11:45-12:00


async def test_mt5_point_in_time_replay() -> None:
    p = mt5_provider(FakeMt5(["XAUUSD"]))
    cut = datetime(2026, 1, 7, 9, 30, tzinfo=UTC)
    bars = await p.ohlcv("XAUUSD", "M15", 3, as_of=cut)
    assert bars[-1].time + timedelta(minutes=15) <= cut and bars[-1].time == cut - timedelta(
        minutes=15
    )


async def test_mt5_tick_time_is_converted_and_spec_overlaid() -> None:
    p = mt5_provider(FakeMt5(["XAUUSD.pro"]))
    t = await p.tick("gold")
    assert (t.bid, t.ask) == (Decimal("2001.25"), Decimal("2001.55"))
    assert t.time == NOW - timedelta(seconds=40)
    spec = await p.instrument_spec("XAUUSD")
    assert spec.max_qty == Decimal("50.0") and spec.lot_step == Decimal("0.01")
    assert spec.contract_multiplier == Decimal("100.0") and spec.venue is Venue.MT5
    with pytest.raises(DataError):
        await p.tick("XAUUSD", as_of=NOW - timedelta(hours=1))


async def test_mt5_symbol_resolution_fails_closed_on_ambiguity_or_absence() -> None:
    with pytest.raises(ProviderConfigError, match="candidates"):
        await mt5_provider(FakeMt5(["XAUUSDm", "XAUUSD.pro"])).ohlcv("XAUUSD", "M15", 2)
    with pytest.raises(ProviderConfigError, match="none"):
        await mt5_provider(FakeMt5(["EURUSD"])).ohlcv("XAUUSD", "M15", 2)
    exact = mt5_provider(FakeMt5(["XAUUSD", "XAUUSDm"]))  # exact match wins over suffix variants
    assert len(await exact.ohlcv("XAUUSD", "M15", 2)) == 2


async def test_mt5_unavailable_sdk_and_terminal_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.data.providers.mt5.import_mt5", lambda: None)  # simulate Linux CI
    absent = Mt5Provider(FakeClock(NOW), mt5_module=None)
    assert absent.available is False
    with pytest.raises(ProviderConfigError) as e:
        await absent.ohlcv("XAUUSD", "M15", 2)
    assert e.value.missing_input == "mt5_sdk"
    with pytest.raises(DataError) as e2:
        await mt5_provider(FakeMt5(["XAUUSD"], init_ok=False)).ohlcv("XAUUSD", "M15", 2)
    assert e2.value.missing_input == "mt5_terminal"
    with pytest.raises(ProviderConfigError):
        await mt5_provider(FakeMt5(["XAUUSD"])).ohlcv("XAUUSD", "H4", 2)  # constant missing on fake
    with pytest.raises(ValueError):
        await mt5_provider(FakeMt5(["XAUUSD"])).ohlcv("XAUUSD", "M15", 0)


async def test_mt5_server_offset_detection_rounds_to_half_hours() -> None:
    p = Mt5Provider(FakeClock(NOW), mt5_module=FakeMt5(["EURUSD"]), server_offset=timedelta(0))  # type: ignore[arg-type]
    assert await p.detect_server_offset() == SERVER_OFFSET  # tick is 40s old; rounded to +2h
    await p.shutdown()


# ---- yfinance ---------------------------------------------------------------------------------
class FakeFrame:
    def __init__(self, rows: list[tuple[datetime, dict[str, float]]]) -> None:
        self._rows = rows

    def iterrows(self):
        return iter(self._rows)


class FakeYf:
    def __init__(self, rows: list[tuple[datetime, dict[str, float]]]) -> None:
        self.rows = rows
        self.requested: list[tuple[str, str]] = []

    def Ticker(self, t: str) -> SimpleNamespace:
        def history(**kw: Any) -> FakeFrame:
            self.requested.append((t, kw["interval"]))
            return FakeFrame(self.rows)

        return SimpleNamespace(history=history)


def _yf_rows(n: int, start: datetime) -> list[tuple[datetime, dict[str, float]]]:
    rows = []
    for i in range(n):
        px = 100.0 + i
        rows.append((start + timedelta(minutes=15 * i),
                     {"Open": px, "High": px + 1, "Low": px - 1, "Close": px + 0.5, "Volume": 5}))  # fmt: skip
    return rows


async def test_yfinance_is_not_execution_grade_and_maps_tickers() -> None:
    start = datetime(2026, 1, 7, 9, 0, tzinfo=UTC)
    rows = _yf_rows(12, start)
    rows.append(
        (start + timedelta(hours=4), {"Open": float("nan"), "High": 1.0, "Low": 1.0, "Close": 1.0})
    )
    fake = FakeYf(rows)
    p = YfinanceProvider(FakeClock(NOW), yf_module=fake)  # type: ignore[arg-type]
    assert p.execution_grade is False and p.delayed is True
    bars = await p.ohlcv("XAUUSD", "M15", 50)
    assert fake.requested == [("GC=F", "15m")]
    assert len(bars) == 12 and bars[-1].time + timedelta(minutes=15) <= NOW  # NaN row dropped
    tick = await p.tick("BTCUSDT")
    assert tick.bid == tick.ask  # no order book on Yahoo -> flat synthetic quote
    assert (await p.instrument_spec("NSE:RELIANCE")).canonical == "NSE:RELIANCE"


async def test_yfinance_config_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    p = YfinanceProvider(FakeClock(NOW), yf_module=FakeYf([]))  # type: ignore[arg-type]
    with pytest.raises(ProviderConfigError):
        await p.ohlcv("XAUUSD", "H4", 5)
    monkeypatch.delitem(YAHOO_TICKERS, "ETHUSDT")  # an instrument with no Yahoo mapping
    with pytest.raises(ProviderConfigError):
        await p.ohlcv("ETHUSDT", "M15", 5)
    with pytest.raises(ValueError):
        await p.ohlcv("XAUUSD", "M15", 0)
    with pytest.raises(DataError):
        await p.tick("XAUUSD")  # empty frame
    with pytest.raises(DataError):
        await p.tick("XAUUSD", as_of=NOW - timedelta(days=1))
    monkeypatch.setattr("app.data.providers.yfinance.import_yfinance", lambda: None)
    missing = YfinanceProvider(FakeClock(NOW), yf_module=None)
    assert missing.available is False
    with pytest.raises(ProviderConfigError):
        await missing.ohlcv("XAUUSD", "M15", 3)


# ---- registry ---------------------------------------------------------------------------------
def test_registry_execution_grade_fails_closed() -> None:
    clock = FakeClock(NOW)
    reg = ProviderRegistry()
    reg.register(Venue.PAPER, FakeProvider(clock))
    reg.register(Venue.YFINANCE, YfinanceProvider(clock, yf_module=FakeYf([])))  # type: ignore[arg-type]
    assert reg.execution_grade(Venue.PAPER) is True
    assert reg.execution_grade(Venue.YFINANCE) is False
    assert reg.execution_grade(Venue.DHAN) is False  # not registered -> not trusted
    assert reg.venues() == sorted([Venue.PAPER, Venue.YFINANCE])
    with pytest.raises(ValueError):
        reg.register(Venue.PAPER, FakeProvider(clock))
    with pytest.raises(ProviderConfigError) as e:
        reg.get(Venue.BYBIT)
    assert e.value.missing_input == "provider:bybit"
