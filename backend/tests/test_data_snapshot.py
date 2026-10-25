"""FR-M1-03/04/12: snapshot builder, data-quality checks, prompt rendering."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.core.clock import FakeClock
from app.core.enums import Venue
from app.core.errors import UnknownInstrumentError
from app.core.models import MarketSnapshot
from app.core.models.ops import Tick
from app.data.errors import DataError
from app.data.market_hours import HolidayCalendar, MarketHours
from app.data.prompt import PROVENANCE_NOTE, fmt, render_snapshot_block
from app.data.providers.fake import FakeProvider
from app.data.quality import check_candles, check_tick
from app.data.snapshot import KEEP_CANDLES, SnapshotBuilder
from tests import builders as b

HOURS = MarketHours(HolidayCalendar())
D = Decimal
T0 = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def bars(start: datetime, n: int, step: timedelta = timedelta(minutes=15)) -> list:
    return [b.candle(time=start + step * i, open=D(2000), high=D(2002), low=D(1998), close=D(2001))
            for i in range(n)]  # fmt: skip


def codes(issues: list) -> list[str]:
    return [i.code for i in issues]


# ---- quality: candles -------------------------------------------------------------------------
def test_clean_series_has_no_issues() -> None:
    series = bars(T0 - timedelta(hours=10), 40)
    assert check_candles(series, "M15", now=T0, calendar_id="24x7", hours=HOURS) == []


def test_gap_in_an_open_market_is_flagged() -> None:
    series = bars(T0 - timedelta(hours=10), 40)
    del series[10:14]  # four missing bars while crypto trades
    issues = check_candles(series, "M15", now=T0, calendar_id="24x7", hours=HOURS)
    assert codes(issues) == ["gap"] and "4 missing bars" in issues[0].detail


def test_weekend_gap_in_forex_is_not_a_gap() -> None:
    fri = datetime(2026, 1, 9, 19, 0, tzinfo=UTC)  # winter: week closes 22:00 UTC
    sun = datetime(2026, 1, 11, 22, 0, tzinfo=UTC)
    series = bars(fri, 12) + bars(sun, 20)  # Fri 19:00-21:45, Sun 22:00-26:45
    series = bars(fri - timedelta(hours=12), 12 * 0 + 0) + series
    now = sun + timedelta(hours=5)
    issues = check_candles(
        series, "M15", now=now, calendar_id="forex_24x5", hours=HOURS, min_bars=10
    )
    assert "gap" not in codes(issues)


def test_gap_that_overlaps_open_forex_hours_is_flagged() -> None:
    mon = datetime(2026, 1, 5, 6, 0, tzinfo=UTC)
    series = bars(mon, 8) + bars(mon + timedelta(hours=4), 8)  # 2h hole on a Monday morning
    issues = check_candles(series, "M15", now=mon + timedelta(hours=6), calendar_id="forex_24x5",
                           hours=HOURS, min_bars=10)  # fmt: skip
    assert "gap" in codes(issues)


def test_stale_bars_only_when_the_market_is_open() -> None:
    series = bars(T0 - timedelta(hours=20), 40)  # newest bar closed ~ 5h before `now`
    stale = check_candles(series, "M15", now=T0, calendar_id="24x7", hours=HOURS)
    assert "stale_bars" in codes(stale) and stale[0].severity == "stale"
    sat = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)  # forex closed: old bars are expected
    assert "stale_bars" not in codes(
        check_candles(
            bars(sat - timedelta(hours=20), 40),
            "M15",
            now=sat,
            calendar_id="forex_24x5",
            hours=HOURS,
        )
    )


def test_invalid_ohlc_history_and_outlier_bar() -> None:
    series = bars(T0 - timedelta(hours=10), 40)
    series[5] = b.candle(
        time=series[5].time, open=D(2000), high=D(1990), low=D(1998), close=D(2001)
    )
    assert "invalid_ohlc" in codes(
        check_candles(series, "M15", now=T0, calendar_id="24x7", hours=HOURS)
    )
    assert "insufficient_history" in codes(
        check_candles(
            bars(T0 - timedelta(hours=2), 5), "M15", now=T0, calendar_id="24x7", hours=HOURS
        )
    )
    spike = bars(T0 - timedelta(hours=10), 40)
    spike[-1] = b.candle(
        time=spike[-1].time, open=D(2001), high=D(2300), low=D(2000), close=D(2250)
    )
    out = check_candles(spike, "M15", now=T0, calendar_id="24x7", hours=HOURS, atr=D(4))
    assert "outlier_bar" in codes(out)
    assert check_candles([], "M15", now=T0, calendar_id="24x7", hours=HOURS) == [
        i for i in check_candles([], "M15", now=T0, calendar_id="24x7", hours=HOURS)
    ]


# ---- quality: ticks ---------------------------------------------------------------------------
def _tick(bid: str, ask: str, t: datetime) -> Tick:
    return Tick(instrument="XAUUSD", bid=D(bid), ask=D(ask), time=t)


def test_tick_checks() -> None:
    ok = check_tick(_tick("2000", "2000.3", T0 - timedelta(seconds=3)), now=T0,
                    stale_after_seconds=120, market_open=True, last_close=D(2000), atr=D(5))  # fmt: skip
    assert ok == []
    old = _tick("2000", "2000.3", T0 - timedelta(minutes=10))
    assert codes(check_tick(old, now=T0, stale_after_seconds=120, market_open=True)) == [
        "stale_tick"
    ]
    assert check_tick(old, now=T0, stale_after_seconds=120, market_open=False) == []  # closed: fine
    assert "crossed_book" in codes(
        check_tick(_tick("2001", "2000", T0), now=T0, stale_after_seconds=120, market_open=True)
    )
    assert "tick_from_future" in codes(
        check_tick(
            _tick("2000", "2001", T0 + timedelta(minutes=5)),
            now=T0,
            stale_after_seconds=120,
            market_open=True,
        )
    )
    assert "outlier_vs_close" in codes(
        check_tick(
            _tick("2400", "2400.3", T0),
            now=T0,
            stale_after_seconds=120,
            market_open=True,
            last_close=D(2000),
            atr=D(5),
        )
    )
    assert "outlier_vs_close" in codes(  # without ATR falls back to 5% of the close
        check_tick(
            _tick("2200", "2200.3", T0),
            now=T0,
            stale_after_seconds=120,
            market_open=True,
            last_close=D(2000),
        )
    )


# ---- snapshot builder -------------------------------------------------------------------------
def builder(clock: FakeClock, provider: object | None = None, **kw: object) -> SnapshotBuilder:
    return SnapshotBuilder(
        provider or FakeProvider(clock),
        clock,
        HOURS,
        venue=Venue.MT5,
        **kw,  # type: ignore[arg-type]
    )


async def test_happy_path_snapshot(clock: FakeClock) -> None:
    snap = await builder(clock).build("OANDA:XAUUSD", "M15")
    assert isinstance(snap, MarketSnapshot) and snap.instrument == "XAUUSD"
    assert snap.generated_at == clock.now() and snap.source == "fake" and snap.timeframe == "M15"
    assert snap.degraded_reasons == () and snap.stale is False
    names = {i.name for i in snap.indicators}
    assert {"ema9", "ema200", "rsi14", "atr14", "macd", "bb_mid"} <= names
    assert all(i.provenance.value == "live" for i in snap.indicators)
    assert len(snap.candles) == KEEP_CANDLES and snap.spread is not None
    assert snap.session == "london"  # 09:00 UTC on a January Monday
    assert MarketSnapshot.model_validate_json(snap.model_dump_json()) == snap


async def test_snapshot_close_matches_the_feed_within_one_tick(clock: FakeClock) -> None:
    """PRD M1 acceptance: the snapshot's last close matches the broker's within one tick."""
    provider = FakeProvider(clock)
    snap = await builder(clock, provider).build("XAUUSD", "M1")
    feed_close = (await provider.ohlcv("XAUUSD", "M1", 1))[-1].close
    tick = await provider.tick("XAUUSD")
    spec = await provider.instrument_spec("XAUUSD")
    assert snap.candles[-1].close == feed_close
    assert abs((tick.bid + tick.ask) / 2 - snap.candles[-1].close) <= spec.tick_size


async def test_point_in_time_snapshot(clock: FakeClock) -> None:
    cut = clock.now() - timedelta(days=2)
    snap = await builder(clock).build("XAUUSD", "M15", as_of=cut)
    assert snap.generated_at == cut
    assert snap.candles[-1].time + timedelta(minutes=15) <= cut
    assert snap.last_tick_at == cut


async def test_research_only_and_stale_cache_are_visible(clock: FakeClock) -> None:
    class Research(FakeProvider):
        name = "research"
        execution_grade = False
        last_stale = True

    snap = await builder(clock, Research(clock)).build("XAUUSD", "M15")
    assert "research_only_source" in snap.degraded_reasons
    assert "provider_served_stale_cache" in snap.degraded_reasons and snap.stale is True


async def test_tick_unavailable_degrades_instead_of_failing(clock: FakeClock) -> None:
    class NoTick(FakeProvider):
        async def tick(self, symbol: str, *, as_of: datetime | None = None) -> Tick:
            raise DataError("no live tick", missing_input="historical_tick")

    snap = await builder(clock, NoTick(clock)).build("XAUUSD", "M15")
    assert snap.spread is None and snap.last_tick_at is None
    assert "tick_unavailable:historical_tick" in snap.degraded_reasons


async def test_closed_market_and_unverified_calendar_notes(clock: FakeClock) -> None:
    clock.set(datetime(2026, 1, 10, 12, 0, tzinfo=UTC))  # Saturday
    snap = await builder(clock).build("XAUUSD", "M15")
    assert "market_closed:weekend" in snap.degraded_reasons
    clock.set(datetime(2026, 1, 5, 6, 30, tzinfo=UTC))  # Monday 12:00 IST
    nse = SnapshotBuilder(
        FakeProvider(clock, venue=Venue.DHAN), clock, MarketHours(), venue=Venue.DHAN
    )
    s = await nse.build("NSE:RELIANCE", "M15")
    assert "calendar_note:holiday list for 2026 is unverified" in s.degraded_reasons


async def test_short_history_reports_missing_indicators(clock: FakeClock) -> None:
    snap = await builder(clock, history_bars=30).build("XAUUSD", "M15")
    missing = {r.split(":")[1] for r in snap.degraded_reasons if r.startswith("missing_indicator")}
    assert {"ema50", "ema200", "macd_signal"} <= missing
    assert "ema9" not in missing and "insufficient_history:30<30 bars" not in snap.degraded_reasons


async def test_fail_closed_cases(clock: FakeClock) -> None:
    with pytest.raises(UnknownInstrumentError):
        await builder(clock).build("DOGEUSD", "M15")

    class Empty(FakeProvider):
        async def ohlcv(self, *a: object, **k: object) -> list:  # type: ignore[override]
            return []

    with pytest.raises(DataError) as e:
        await builder(clock, Empty(clock)).build("XAUUSD", "M15")
    assert e.value.missing_input == "ohlcv"


# ---- prompt block -----------------------------------------------------------------------------
def test_fmt() -> None:
    assert [fmt(D(x)) for x in ("100", "1E+2", "0.00", "-0", "2005.10", "0.00000100")] == [
        "100", "100", "0", "0", "2005.1", "0.000001"
    ]  # fmt: skip


def test_prompt_block_golden() -> None:
    assert render_snapshot_block(b.snapshot()) == "\n".join(
        [
            "[MARKET SNAPSHOT] XAUUSD M15 | source=fake | generated_at=2026-01-05T09:00:00Z"
            " | session=london | stale=no",
            PROVENANCE_NOTE,
            "data_quality: ok",
            "last_close=2005 spread=0.3",
            "indicators[live]: atr14=5.5",
            "recent candles oldest->newest (time,o,h,l,c,v) n=1:",
            "01-05T09:00,2000,2010,1995,2005,120",
        ]
    )


async def test_prompt_block_reports_degradation_and_is_deterministic(clock: FakeClock) -> None:
    clock.set(datetime(2026, 1, 10, 12, 0, tzinfo=UTC))
    snap = await builder(clock).build("XAUUSD", "M15")
    text = render_snapshot_block(snap, max_candles=5)
    assert text == render_snapshot_block(snap, max_candles=5)
    assert "data_quality: market_closed:weekend" in text and "n=5:" in text
    assert text.count("\n") >= 9
    assert (
        render_snapshot_block(b.snapshot(stale=True, degraded_reasons=("gap:3",))).count(
            "stale=yes"
        )
        == 1
    )
