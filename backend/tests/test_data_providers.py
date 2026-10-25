"""Providers: Fake/CSV determinism, point-in-time rules, look-ahead guard, Bybit (recorded live)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from app.core.clock import FakeClock
from app.core.enums import Venue
from app.core.interfaces import MarketDataProvider
from app.data.errors import DataError, LookAheadError, ProviderConfigError, ProviderUnavailableError
from app.data.providers.base import (
    PitGuardedProvider,
    completed_only,
    require_live_tick,
    timeframe_delta,
)
from app.data.providers.bybit import BybitProvider, funding_window_active
from app.data.providers.fake import CsvReplayProvider, FakeProvider
from app.data.resilience import CircuitBreaker, ResilientCall
from tests.builders import candle

FIX = Path(__file__).parent / "fixtures" / "bybit"
BYBIT_NOW = datetime.fromtimestamp(1792340815.189, UTC)  # the "time" recorded in the fixtures


def utc(*a: int) -> datetime:
    return datetime(*a, tzinfo=UTC)


# ---- base helpers -----------------------------------------------------------------------------
def test_timeframes() -> None:
    assert timeframe_delta("m15") == timedelta(minutes=15)
    assert timeframe_delta("D1") == timedelta(days=1)
    with pytest.raises(DataError) as e:
        timeframe_delta("M7")
    assert e.value.missing_input == "timeframe"


def test_completed_only_drops_forming_bar_dedupes_and_sorts() -> None:
    t0 = utc(2026, 1, 5, 9, 0)
    bars = [candle(time=t0 + timedelta(minutes=15 * i)) for i in (2, 0, 1, 1, 3)]
    out = completed_only(bars, "M15", t0 + timedelta(minutes=45))  # bar 3 closes at 10:00 > as_of
    assert [c.time for c in out] == [t0, t0 + timedelta(minutes=15), t0 + timedelta(minutes=30)]


def test_live_tick_refuses_the_past(clock: FakeClock) -> None:
    require_live_tick(clock, None, "p")
    require_live_tick(clock, clock.now() - timedelta(seconds=5), "p")
    with pytest.raises(DataError) as e:
        require_live_tick(clock, clock.now() - timedelta(hours=1), "p")
    assert e.value.missing_input == "historical_tick"


# ---- FakeProvider -----------------------------------------------------------------------------
async def test_fake_conforms_and_is_internally_consistent(clock: FakeClock) -> None:
    p = FakeProvider(clock)
    assert isinstance(p, MarketDataProvider)
    bars = await p.ohlcv("XAUUSD", "M15", 50)
    assert len(bars) == 50
    assert all(b.low <= min(b.open, b.close) and b.high >= max(b.open, b.close) for b in bars)
    assert all(b.close % Decimal("0.01") == 0 for b in bars)  # on the instrument tick grid
    assert bars[1].open == bars[0].close  # continuous path
    assert all(bars[i].time < bars[i + 1].time for i in range(49))
    assert bars[-1].time + timedelta(minutes=15) <= clock.now()


async def test_fake_history_is_prefix_stable_across_as_of(clock: FakeClock) -> None:
    """The replay at an earlier as_of equals the live history up to that point (FR-M9 readiness)."""
    p = FakeProvider(clock)
    live = await p.ohlcv("EURUSD", "M5", 200)
    cut = live[120].time + timedelta(minutes=5)  # as_of = close of bar 120
    replay = await p.ohlcv("EURUSD", "M5", 121, as_of=cut)
    assert list(replay) == list(live[:121])


async def test_fake_is_deterministic_and_seed_sensitive(clock: FakeClock) -> None:
    a = await FakeProvider(clock, seed=1).ohlcv("BTCUSDT", "H1", 30)
    assert a == await FakeProvider(clock, seed=1).ohlcv("BTCUSDT", "H1", 30)
    assert a != await FakeProvider(clock, seed=2).ohlcv("BTCUSDT", "H1", 30)


async def test_fake_tick_spec_and_symbol_aliases(clock: FakeClock) -> None:
    p = FakeProvider(clock)
    t = await p.tick("OANDA:XAUUSD")
    assert t.instrument == "XAUUSD" and t.ask > t.bid and t.time == clock.now()
    assert (await p.instrument_spec("gold")).tick_size == Decimal("0.01")
    past = clock.now() - timedelta(days=1)
    assert (await p.tick("XAUUSD", as_of=past)).time == past  # replay-capable: no live-only rule
    with pytest.raises(ValueError):
        await p.ohlcv("XAUUSD", "M5", 0)
    with pytest.raises(ValueError):
        await p.ohlcv("XAUUSD", "M5", 5, as_of=datetime(2026, 1, 1))  # naive


# ---- CsvReplayProvider ------------------------------------------------------------------------
def _write_csv(path: Path, start: datetime, n: int) -> None:
    rows = ["time,open,high,low,close,volume"]
    for i in range(n):
        t = start + timedelta(minutes=i)
        px = 2000 + i
        rows.append(f"{t.isoformat()},{px},{px + 1},{px - 1},{px + 0.5},10")
    path.write_text("\n".join(rows), encoding="utf-8")


async def test_csv_replay_is_point_in_time(tmp_path: Path, clock: FakeClock) -> None:
    start = utc(2026, 1, 5, 8, 0)
    _write_csv(tmp_path / "XAUUSD_M1.csv", start, 120)
    p = CsvReplayProvider(tmp_path, clock)
    bars = await p.ohlcv("XAUUSD", "M1", 1000, as_of=start + timedelta(minutes=30))
    assert len(bars) == 30 and bars[-1].time == start + timedelta(minutes=29)
    tick = await p.tick("XAUUSD", as_of=start + timedelta(minutes=30))
    assert tick.bid == Decimal("2029.5") and tick.time == start + timedelta(minutes=30)
    with pytest.raises(DataError) as e:
        await p.ohlcv("XAUUSD", "M5", 5)
    assert "XAUUSD_M5.csv" in (e.value.missing_input or "")
    with pytest.raises(DataError):
        await p.tick("XAUUSD", as_of=start)  # nothing completed yet
    assert (await p.instrument_spec("XAUUSD")).venue is Venue.MT5


# ---- look-ahead guard -------------------------------------------------------------------------
class LeakyProvider:
    """Deliberately ignores as_of and returns the forming bar + a future tick."""

    name = "leaky"

    def __init__(self, now: datetime) -> None:
        self._now = now

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> list[object]:
        t = self._now - timedelta(minutes=15)  # opened 15m ago -> closes in the FUTURE of as_of-ish
        return [candle(time=t)]

    async def tick(self, symbol: str, *, as_of: datetime | None = None) -> object:
        from app.core.models.ops import Tick

        return Tick(instrument=symbol, bid=Decimal(1), ask=Decimal(2), time=self._now)

    async def instrument_spec(self, symbol: str) -> object:
        raise NotImplementedError


async def test_pit_guard_catches_a_leaking_provider() -> None:
    as_of = utc(2026, 1, 5, 9, 0)
    guarded = PitGuardedProvider(LeakyProvider(as_of + timedelta(minutes=10)))  # type: ignore[arg-type]
    with pytest.raises(LookAheadError) as e:
        await guarded.ohlcv("XAUUSD", "M15", 1, as_of=as_of)
    assert e.value.missing_input == "point_in_time"
    with pytest.raises(LookAheadError):
        await guarded.tick("XAUUSD", as_of=as_of)


async def test_pit_guard_passes_a_correct_provider_and_live_calls(clock: FakeClock) -> None:
    g = PitGuardedProvider(FakeProvider(clock))
    assert g.name == "pit(fake)" and g.execution_grade is True
    bars = await g.ohlcv("XAUUSD", "M15", 20, as_of=clock.now() - timedelta(hours=3))
    assert len(bars) == 20
    await g.ohlcv("XAUUSD", "M15", 5)  # live (no as_of): nothing to enforce
    await g.tick("XAUUSD", as_of=clock.now())
    assert (await g.instrument_spec("XAUUSD")).canonical == "XAUUSD"


# ---- Bybit (fixtures recorded from the live public API) ---------------------------------------
def _fixture(name: str) -> dict[str, object]:
    return json.loads((FIX / name).read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def _bybit(clock: FakeClock, handler: object = None, **kw: object) -> BybitProvider:
    def default(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v5/market/kline":
            return httpx.Response(200, json=_fixture("kline_btcusdt_15.json"))
        if path == "/v5/market/tickers":
            return httpx.Response(200, json=_fixture("tickers_btcusdt.json"))
        if path == "/v5/market/instruments-info":
            return httpx.Response(200, json=_fixture("instruments_btcusdt.json"))
        return httpx.Response(404)

    return BybitProvider(
        clock,
        transport=httpx.MockTransport(handler or default),
        **kw,  # type: ignore[arg-type]
    )


@pytest.fixture
def bybit_clock() -> FakeClock:
    return FakeClock(BYBIT_NOW)


async def test_bybit_klines_exclude_forming_bar_and_are_ascending(bybit_clock: FakeClock) -> None:
    p = _bybit(bybit_clock)
    assert isinstance(p, MarketDataProvider)
    bars = await p.ohlcv("BTCUSDT.P", "M15", 10)
    assert len(bars) == 10
    assert all(bars[i].time < bars[i + 1].time for i in range(9))
    newest_row_start = datetime.fromtimestamp(1792340100000 / 1000, UTC)  # first (forming) row
    assert bars[-1].time < newest_row_start  # the forming bar was dropped
    assert bars[-1].time + timedelta(minutes=15) <= BYBIT_NOW
    assert bars[-1].close == Decimal("81134.4")  # fixture row 2: ["1792339200000","81130.2",...]
    assert isinstance(bars[0].open, Decimal)


async def test_bybit_klines_as_of_in_the_past_hide_later_bars(bybit_clock: FakeClock) -> None:
    p = _bybit(bybit_clock)
    cut = datetime.fromtimestamp(1792336500000 / 1000, UTC) + timedelta(minutes=15)
    bars = await p.ohlcv("BTCUSDT", "M15", 100, as_of=cut)
    assert bars[-1].time + timedelta(minutes=15) <= cut
    assert all(b.time < datetime.fromtimestamp(1792336500000 / 1000, UTC) + timedelta(seconds=1)
               for b in bars)  # fmt: skip


async def test_bybit_sends_end_param_only_for_historical_requests(bybit_clock: FakeClock) -> None:
    seen: list[dict[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(dict(req.url.params))
        return httpx.Response(200, json=_fixture("kline_btcusdt_15.json"))

    p = _bybit(bybit_clock, handler)
    await p.ohlcv("BTCUSDT", "M15", 5)
    await p.ohlcv("BTCUSDT", "M15", 6, as_of=BYBIT_NOW - timedelta(hours=2))
    assert "end" not in seen[0] and "end" in seen[1]
    assert seen[0]["symbol"] == "BTCUSDT" and seen[0]["category"] == "linear"


async def test_bybit_tick_and_funding(bybit_clock: FakeClock) -> None:
    p = _bybit(bybit_clock)
    t = await p.tick("BTCUSDT")
    assert (t.bid, t.ask) == (Decimal("81215.80"), Decimal("81215.90"))
    assert t.time == datetime.fromtimestamp(1792340814994 / 1000, UTC)  # server time in the payload
    f = await p.funding("BTCUSDT")
    assert f.rate == Decimal("0.00001767") and f.interval_minutes == 480
    assert f.next_funding_time == datetime.fromtimestamp(1792368000, UTC)
    assert f.next_funding_time.hour in (0, 8, 16)
    assert funding_window_active(f.next_funding_time - timedelta(minutes=2), f.next_funding_time)
    assert not funding_window_active(f.next_funding_time - timedelta(hours=1), f.next_funding_time)
    with pytest.raises(DataError):
        await p.tick("BTCUSDT", as_of=BYBIT_NOW - timedelta(days=1))


async def test_bybit_instrument_spec_is_exchange_authoritative(bybit_clock: FakeClock) -> None:
    spec = await _bybit(bybit_clock).instrument_spec("BTCUSDT")
    assert (spec.tick_size, spec.lot_step, spec.min_qty) == (
        Decimal("0.10"), Decimal("0.001"), Decimal("0.001"),
    )  # fmt: skip
    assert spec.max_qty == Decimal("1500.000") and spec.max_leverage == Decimal("150.00")
    assert spec.venue is Venue.BYBIT and spec.currency == "USDT"


async def test_bybit_non_trading_instrument_fails_closed(bybit_clock: FakeClock) -> None:
    body = _fixture("instruments_btcusdt.json")
    body["result"]["list"][0]["status"] = "Closed"  # type: ignore[index]
    p = _bybit(bybit_clock, lambda r: httpx.Response(200, json=body))
    with pytest.raises(DataError) as e:
        await p.instrument_spec("BTCUSDT")
    assert e.value.missing_input == "instrument_status"


async def test_bybit_error_codes_and_unsupported_timeframe(bybit_clock: FakeClock) -> None:
    limited = _bybit(
        bybit_clock,
        lambda r: httpx.Response(200, json={"retCode": 10006, "retMsg": "Too many visits"}),
        resilient=ResilientCall("bybit", bybit_clock, retries=0),
    )
    with pytest.raises(ProviderUnavailableError):
        await limited.ohlcv("BTCUSDT", "M15", 5)
    with pytest.raises(ProviderConfigError):
        await _bybit(bybit_clock).ohlcv("BTCUSDT", "M7", 5)
    empty = _bybit(
        bybit_clock,
        lambda r: httpx.Response(200, json={"retCode": 0, "result": {"list": []}, "time": 1}),
    )
    with pytest.raises(DataError):
        await empty.tick("BTCUSDT")
    with pytest.raises(DataError):
        await empty.instrument_spec("BTCUSDT")
    with pytest.raises(ValueError):
        await _bybit(bybit_clock).ohlcv("BTCUSDT", "M15", 0)


async def test_bybit_network_cut_serves_stale_cache_and_flags_it(bybit_clock: FakeClock) -> None:
    """PRD M1 acceptance through a real provider: cut the network, still answer, flag stale."""
    up = {"ok": True}

    def handler(req: httpx.Request) -> httpx.Response:
        if not up["ok"]:
            raise httpx.ConnectError("network cut")
        return httpx.Response(200, json=_fixture("kline_btcusdt_15.json"))

    async def nosleep(_: float) -> None:
        return None

    p = _bybit(
        bybit_clock, handler, cache_ttl=10.0,
        resilient=ResilientCall("bybit", bybit_clock, retries=1, sleep=nosleep,
                                breaker=CircuitBreaker(bybit_clock, failure_threshold=5)),
    )  # fmt: skip
    first = await p.ohlcv("BTCUSDT", "M15", 10)
    assert p.last_stale is False
    bybit_clock.advance(seconds=60)  # cached entry now expired
    up["ok"] = False
    second = await p.ohlcv("BTCUSDT", "M15", 10)
    assert p.last_stale is True and second == first


async def test_bybit_testnet_flag_and_close(bybit_clock: FakeClock) -> None:
    p = _bybit(bybit_clock, base_url="https://api-testnet.bybit.com")
    assert p.is_testnet
    await p.aclose()
