"""TradingView-backed candles (HNYZON_DATA_PROVIDER=tradingview) and the live-source wiring in the composition root."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from app.composition import _data_providers
from app.core.clock import FakeClock
from app.core.config import load_settings
from app.core.enums import Venue
from app.core.instruments import InstrumentMaster
from app.data.chart import McpToolResult
from app.data.errors import DataError, ProviderConfigError
from app.data.providers.demo import DemoProvider
from app.data.providers.mt5 import Mt5Provider
from app.data.providers.tradingview import TradingViewProvider
from app.data.tradingview import SwitchableChartBridge

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
T0 = int(datetime(2026, 1, 5, 11, 0, tzinfo=UTC).timestamp())


class FakeClient:
    def __init__(self, bars: Any = None, quote: Any = None, fail: str | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.bars, self.quote, self.fail = bars, quote, fail

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> McpToolResult:
        self.calls.append((name, arguments))
        if name == self.fail:
            return McpToolResult(is_error=True)
        if name == "data_get_ohlcv":
            return McpToolResult(data={"bars": self.bars})
        if name == "quote_get":
            return McpToolResult(data=self.quote)
        return McpToolResult(data={"success": True})


def _bars() -> list[dict[str, float]]:
    # five M15 bars opening 11:00 .. 12:00; the 12:00 bar is still forming at NOW
    return [
        {
            "time": T0 + i * 900,
            "open": 2000 + i,
            "high": 2002 + i,
            "low": 1999 + i,
            "close": 2001 + i,
            "volume": 10,
        }
        for i in range(5)
    ]


def _provider(client: FakeClient | None) -> TradingViewProvider:
    return TradingViewProvider(
        FakeClock(NOW), lambda: client, master=InstrumentMaster.from_yaml(), settle=0
    )


async def test_candles_come_from_the_chart_and_the_forming_bar_is_dropped() -> None:
    client = FakeClient(bars=_bars())
    candles = await _provider(client).ohlcv("XAUUSD", "M15", 10)
    # bars open 11:00, 11:15, 11:30, 11:45, 12:00; only those closed by 12:00 are completed
    assert [c.time.minute for c in candles] == [0, 15, 30, 45]
    assert candles[0].open == 2000 and candles[-1].close == 2004
    names = [n for n, _ in client.calls]
    assert names[:2] == ["chart_set_symbol", "chart_set_timeframe"]
    assert client.calls[0][1] == {"symbol": "OANDA:XAUUSD"}
    assert client.calls[1][1] == {"timeframe": "15"}


async def test_repeat_reads_are_served_from_a_short_cache() -> None:
    client = FakeClient(bars=_bars())
    provider = _provider(client)
    await provider.ohlcv("XAUUSD", "M15", 3)
    await provider.ohlcv("XAUUSD", "M15", 3)
    assert [n for n, _ in client.calls].count("data_get_ohlcv") == 1


async def test_not_connected_fails_closed_with_a_config_error() -> None:
    with pytest.raises(ProviderConfigError, match="not connected"):
        await _provider(None).ohlcv("XAUUSD", "M15", 3)


async def test_bridge_errors_and_empty_charts_raise_data_errors() -> None:
    with pytest.raises(DataError):
        await _provider(FakeClient(bars=_bars(), fail="chart_set_symbol")).ohlcv("XAUUSD", "M15", 3)
    with pytest.raises(DataError, match="no bars"):
        await _provider(FakeClient(bars=[])).ohlcv("XAUUSD", "M15", 3)
    with pytest.raises(DataError, match="malformed"):
        await _provider(FakeClient(bars=[{"time": T0}])).ohlcv("XAUUSD", "M15", 3)


async def test_tick_uses_the_quote_and_is_never_execution_grade() -> None:
    provider = _provider(FakeClient(quote={"last": 2001.5}))
    tick = await provider.tick("XAUUSD")
    assert str(tick.bid) == "2001.5" and str(tick.ask) == "2001.5"
    assert provider.execution_grade is False
    with pytest.raises(DataError, match="no price"):
        await _provider(FakeClient(quote={})).tick("XAUUSD")


def test_live_sources_replace_only_the_mt5_venue() -> None:
    clock, master = FakeClock(), InstrumentMaster.from_yaml()
    mt5 = _data_providers(load_settings(data_provider="mt5"), clock, master)
    assert isinstance(mt5.get(Venue.MT5), Mt5Provider)
    assert isinstance(mt5.get(Venue.PAPER), DemoProvider)
    tv = _data_providers(
        load_settings(data_provider="tradingview"), clock, master, SwitchableChartBridge()
    )
    assert isinstance(tv.get(Venue.MT5), TradingViewProvider)
    assert isinstance(tv.get(Venue.PAPER), DemoProvider)
    assert tv.execution_grade(Venue.MT5) is False
