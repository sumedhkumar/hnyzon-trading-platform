"""Dhan provider against doc-derived fixtures (NOT live-verified; see docs/data-contracts.md)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.core.clock import FakeClock
from app.core.interfaces import MarketDataProvider
from app.data.errors import DataError, ProviderConfigError, ProviderUnavailableError
from app.data.providers.dhan import (
    DhanProvider,
    DhanScripMaster,
    candles_from_arrays,
)
from app.data.resilience import ResilientCall
from tests.fakes import FakeKeyVault

FIX = Path(__file__).parent / "fixtures" / "dhan"
IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 1, 5, 6, 30, tzinfo=UTC)  # Monday 12:00 IST


def scrip() -> DhanScripMaster:
    return DhanScripMaster.from_csv((FIX / "scrip_master_compact.csv").read_text(encoding="utf-8"))


def arrays(start: datetime, n: int, step: timedelta, base: int = 2900) -> dict[str, list[object]]:
    ts = [start + step * i for i in range(n)]
    return {
        "open": [float(base + i) for i in range(n)],
        "high": [float(base + i + 2) for i in range(n)],
        "low": [float(base + i - 2) for i in range(n)],
        "close": [float(base + i + 1) for i in range(n)],
        "volume": [1000 + i for i in range(n)],
        "timestamp": [int(t.timestamp()) for t in ts],
        "open_interest": [0] * n,
    }


@pytest.fixture
async def vault() -> FakeKeyVault:
    v = FakeKeyVault()
    await v.put_secret("dhan:access_token", "jwt-token-value")
    await v.put_secret("dhan:client_id", "1000000001")
    return v


def provider(
    vault: FakeKeyVault, handler: object, clock: FakeClock | None = None, **kw: object
) -> DhanProvider:
    return DhanProvider(
        clock or FakeClock(NOW),
        vault,
        scrip_master=scrip(),
        transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
        **kw,  # type: ignore[arg-type]
    )


# ---- scrip master -----------------------------------------------------------------------------
def test_scrip_master_resolves_equity_on_nse_only() -> None:
    inst = scrip().resolve("RELIANCE", date(2026, 1, 5))
    assert (inst.security_id, inst.exchange_segment, inst.instrument) == (
        "2885",
        "NSE_EQ",
        "EQUITY",
    )
    assert inst.tick_size == Decimal("0.0500")  # BSE row (500325) is ignored


def test_scrip_master_future_rolls_to_nearest_unexpired_contract() -> None:
    s = scrip()
    assert s.resolve("NIFTY-FUT", date(2026, 1, 5)).security_id == "35001"  # Dec contract expired
    assert (
        s.resolve("NIFTY-FUT", date(2026, 1, 27)).security_id == "35001"
    )  # expiry day still valid
    assert s.resolve("NIFTY-FUT", date(2026, 1, 28)).security_id == "35002"  # rolled to Feb
    with pytest.raises(DataError):
        s.resolve("NIFTY-FUT", date(2026, 3, 1))  # none left -> fail closed
    with pytest.raises(DataError):
        s.resolve("NOSUCH", date(2026, 1, 5))
    assert s.resolve("NIFTY-FUT", date(2026, 1, 5)).lot_size == 75


def test_candles_from_arrays_validates_shape() -> None:
    ok = candles_from_arrays(arrays(NOW, 3, timedelta(minutes=15)))
    assert len(ok) == 3 and ok[0].close == Decimal("2901.0") and isinstance(ok[0].open, Decimal)
    bad = arrays(NOW, 3, timedelta(minutes=15))
    bad["close"] = bad["close"][:2]
    with pytest.raises(Exception, match="differ in length"):
        candles_from_arrays(bad)  # type: ignore[arg-type]
    with pytest.raises(Exception, match="malformed"):
        candles_from_arrays({"open": []})


# ---- intraday / daily -------------------------------------------------------------------------
async def test_intraday_request_shape_headers_and_point_in_time(vault: FakeKeyVault) -> None:
    seen: list[httpx.Request] = []
    start = datetime(2026, 1, 5, 9, 15, tzinfo=IST).astimezone(UTC)  # first bar of the session

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json=arrays(start, 24, timedelta(minutes=15)))

    p = provider(vault, handler)
    assert isinstance(p, MarketDataProvider)
    bars = await p.ohlcv("NSE:RELIANCE", "M15", 10)
    req = seen[0]
    assert req.url.path == "/v2/charts/intraday"
    assert (
        req.headers["access-token"] == "jwt-token-value"
        and req.headers["client-id"] == "1000000001"
    )
    body = json.loads(req.content)
    assert body["securityId"] == "2885" and body["exchangeSegment"] == "NSE_EQ"
    assert body["instrument"] == "EQUITY" and body["interval"] == "15" and body["oi"] is False
    assert len(body["toDate"]) == 19 and body["toDate"] == "2026-01-05 12:00:00"  # IST, doc format
    assert len(bars) == 10 and bars[-1].time + timedelta(minutes=15) <= NOW  # forming bar dropped
    assert all(bars[i].time < bars[i + 1].time for i in range(9))
    early = await p.ohlcv("RELIANCE", "M15", 100, as_of=start + timedelta(minutes=60))
    assert len(early) == 4 and early[-1].time + timedelta(minutes=15) <= start + timedelta(
        minutes=60
    )


async def test_daily_uses_historical_endpoint_and_waits_a_day_before_trusting_a_bar(
    vault: FakeKeyVault,
) -> None:
    seen: list[httpx.Request] = []
    day0 = datetime(2026, 1, 1, 0, 0, tzinfo=IST).astimezone(UTC)  # IST-midnight epoch (per docs)

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json=arrays(day0, 5, timedelta(days=1)))

    p = provider(vault, handler)
    bars = await p.ohlcv("RELIANCE", "D1", 10)
    body = json.loads(seen[0].content)
    assert seen[0].url.path == "/v2/charts/historical" and body["expiryCode"] == 0
    assert len(body["fromDate"]) == 10
    # 5 daily bars Jan 1..5 (IST); "now" is Jan 5 12:00 IST so Jan 5's bar is NOT complete yet
    assert [b.time.astimezone(IST).day for b in bars] == [1, 2, 3, 4]


async def test_intraday_config_errors_and_missing_credentials(vault: FakeKeyVault) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=arrays(NOW, 3, timedelta(minutes=15)))

    p = provider(vault, handler)
    with pytest.raises(ProviderConfigError):
        await p.ohlcv("RELIANCE", "M30", 5)  # Dhan has no 30-minute bars
    with pytest.raises(ProviderConfigError, match="90-day"):
        await p.ohlcv("RELIANCE", "H1", 5000)
    with pytest.raises(ValueError):
        await p.ohlcv("RELIANCE", "M15", 0)
    nocreds = provider(FakeKeyVault(), handler)
    with pytest.raises(ProviderUnavailableError):  # config error is wrapped by the resilience layer
        await nocreds.ohlcv("RELIANCE", "M15", 5)


async def test_malformed_chart_response_fails_closed(vault: FakeKeyVault) -> None:
    p = provider(
        vault,
        lambda r: httpx.Response(200, json={"open": [1]}),
        resilient=ResilientCall("dhan", FakeClock(NOW), retries=0),
    )
    with pytest.raises(ProviderUnavailableError):
        await p.ohlcv("RELIANCE", "M15", 5)


# ---- quote / tick -----------------------------------------------------------------------------
async def test_tick_from_market_depth(vault: FakeKeyVault) -> None:
    seen: list[dict[str, object]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return httpx.Response(200, json=json.loads((FIX / "quote_reliance.json").read_text()))

    t = await provider(vault, handler).tick("RELIANCE")
    assert seen[0] == {"NSE_EQ": [2885]}
    assert (t.bid, t.ask) == (Decimal("2900.1"), Decimal("2900.15"))
    assert t.time == datetime(2026, 1, 5, 10, 0, tzinfo=IST).astimezone(UTC)
    assert t.spread == Decimal("0.05")


async def test_empty_order_book_fails_closed(vault: FakeKeyVault) -> None:
    body = json.loads((FIX / "quote_reliance.json").read_text())
    for side in ("buy", "sell"):
        for lvl in body["data"]["NSE_EQ"]["2885"]["depth"][side]:
            lvl["price"] = 0
    with pytest.raises(DataError) as e:
        await provider(vault, lambda r: httpx.Response(200, json=body)).tick("RELIANCE")
    assert e.value.missing_input == "quote_depth"


async def test_malformed_quote_and_past_tick(vault: FakeKeyVault) -> None:
    p = provider(vault, lambda r: httpx.Response(200, json={"data": {}}))
    with pytest.raises(ProviderUnavailableError) as e:  # malformed payloads are never cached
        await p.tick("RELIANCE")
    assert e.value.missing_input == "dhan"
    with pytest.raises(DataError):
        await p.tick("RELIANCE", as_of=NOW - timedelta(days=1))


async def test_trade_time_falls_back_to_clock_for_sentinel_dates(vault: FakeKeyVault) -> None:
    body = json.loads((FIX / "quote_reliance.json").read_text())
    body["data"]["NSE_EQ"]["2885"]["last_trade_time"] = "01/01/1980 00:00:00"
    t = await provider(vault, lambda r: httpx.Response(200, json=body)).tick("RELIANCE")
    assert t.time == NOW
    body["data"]["NSE_EQ"]["2885"]["last_trade_time"] = "garbage"
    assert (
        await provider(vault, lambda r: httpx.Response(200, json=body)).tick("RELIANCE")
    ).time == NOW


# ---- instrument spec / scrip master download --------------------------------------------------
async def test_spec_overlays_exchange_lot_and_tick(vault: FakeKeyVault) -> None:
    p = provider(vault, lambda r: httpx.Response(500))
    fut = await p.instrument_spec("NIFTY1!")
    assert fut.contract_multiplier == Decimal(75) and fut.tick_size == Decimal("0.1000")
    assert fut.tick_value == Decimal("7.5000") and fut.canonical == "NSE:NIFTY-FUT"
    eq = await p.instrument_spec("RELIANCE")
    assert eq.tick_value == Decimal("0.0500") and eq.product_types == ("MIS", "CNC")


async def test_scrip_master_is_downloaded_once_and_cached(vault: FakeKeyVault) -> None:
    csv_text = (FIX / "scrip_master_compact.csv").read_text(encoding="utf-8")
    hits = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        hits["n"] += 1
        return httpx.Response(200, text=csv_text)

    p = DhanProvider(
        FakeClock(NOW), vault, transport=httpx.MockTransport(handler),
        scrip_master_url="https://images.dhan.co/api-data/api-scrip-master.csv",
    )  # fmt: skip
    s1, s2 = await p.instrument_spec("RELIANCE"), await p.instrument_spec("RELIANCE")
    assert s1 == s2 and hits["n"] == 1
    await p.aclose()
