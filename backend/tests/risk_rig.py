"""Fixtures for risk-engine tests: one valid scenario per venue, then tests mutate single inputs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.core.enums import CalibrationStatus, Environment, Side, TradeProfile, Venue
from app.core.instruments import InstrumentMaster
from app.core.models import AccountState, Candle, Indicator, MarketSnapshot, Position
from app.risk.inputs import (
    CircuitLimits,
    DataQuality,
    EventRisk,
    PerformanceState,
    RiskInputs,
    Signal,
)
from app.risk.killswitch import KillSwitchState
from app.risk.limits import RiskLimits

D = Decimal
NOW = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)  # Monday 09:00 UTC = 14:30 IST
MASTER = InstrumentMaster.from_yaml()


def snapshot(
    instrument: str, close: str, atr: str, spread: str, session: str | None, venue_spec: Any
) -> MarketSnapshot:
    c = D(close)
    candle = Candle(
        time=NOW - timedelta(minutes=15),
        open=c,
        high=c + D("1"),
        low=c - D("1"),
        close=c,
        volume=D(10),
    )
    return MarketSnapshot(
        instrument=instrument, timeframe="M15", generated_at=NOW, source="test", candles=(candle,),
        indicators=(Indicator(name="atr14", value=D(atr)),), session=session, spread=D(spread),
        last_tick_at=NOW,
    )  # fmt: skip


def account(
    venue: Venue,
    currency: str,
    equity: str,
    *,
    env: Environment = Environment.PAPER,
    free_margin: str | None = None,
) -> AccountState:
    return AccountState(
        account_ref="acct-****0001", venue=venue, environment=env, currency=currency, equity=D(equity),
        balance=D(equity), day_start_balance=D(equity), free_margin=D(free_margin) if free_margin else None, as_of=NOW,
    )  # fmt: skip


def perf(equity: str) -> PerformanceState:
    return PerformanceState(week_pnl=D(0), week_start_equity=D(equity), peak_equity=D(equity))


def _base(instrument: str, venue: Venue, **kw: Any) -> RiskInputs:
    spec = MASTER.resolve(instrument, venue)
    defaults: dict[str, Any] = dict(
        instrument=instrument, signal=Signal(direction=Side.BUY, source="ai", confidence=70),
        mode="manual", profile=TradeProfile.INTRADAY, now=NOW, calibration=CalibrationStatus.NOT_CALIBRATED,
        positions=(), spec=spec, data_quality=DataQuality(usable=True), events=EventRisk(),
        kill_switch=KillSwitchState(),
    )  # fmt: skip
    defaults.update(kw)
    return RiskInputs(**defaults)


def mt5_gold(**kw: Any) -> RiskInputs:
    spec = MASTER.resolve("XAUUSD", Venue.MT5)
    base = dict(
        account=account(Venue.MT5, "USD", "10000"), snapshot=snapshot("XAUUSD", "2000", "5.5", "0.3", "london", spec),
        performance=perf("10000"),
    )  # fmt: skip
    return _base("XAUUSD", Venue.MT5, **{**base, **kw})


def dhan_reliance(**kw: Any) -> RiskInputs:
    spec = MASTER.resolve("NSE:RELIANCE", Venue.DHAN)
    base = dict(
        account=account(Venue.DHAN, "INR", "1000000"),
        snapshot=snapshot("NSE:RELIANCE", "2900.10", "12", "0.05", "nse_regular", spec),
        performance=perf("1000000"), product_type="MIS",
    )  # fmt: skip
    return _base("NSE:RELIANCE", Venue.DHAN, **{**base, **kw})


def dhan_nifty(**kw: Any) -> RiskInputs:
    spec = MASTER.resolve("NSE:NIFTY-FUT", Venue.DHAN)
    base = dict(
        account=account(Venue.DHAN, "INR", "2000000", free_margin="1500000"),
        snapshot=snapshot("NSE:NIFTY-FUT", "24000", "120", "0.1", "nse_regular", spec),
        performance=perf("2000000"), product_type="MIS",
    )  # fmt: skip
    return _base("NSE:NIFTY-FUT", Venue.DHAN, **{**base, **kw})


def bybit_btc(**kw: Any) -> RiskInputs:
    spec = MASTER.resolve("BTCUSDT", Venue.BYBIT)
    base = dict(
        account=account(Venue.BYBIT, "USDT", "10000"),
        snapshot=snapshot("BTCUSDT", "80000", "200", "0.1", "asia", spec), performance=perf("10000"),
    )  # fmt: skip
    return _base("BTCUSDT", Venue.BYBIT, **{**base, **kw})


def limits(*instruments: str, **kw: Any) -> RiskLimits:
    return RiskLimits(allowed_instruments=instruments or ("XAUUSD",), **kw)


def position(
    instrument: str,
    side: Side,
    pid: str = "p1",
    venue: Venue = Venue.MT5,
    tags: tuple[str, ...] = ("hnyzon:s1",),
) -> Position:
    return Position(id=pid, instrument=instrument, venue=venue, side=side, qty=D("0.1"), entry_price=D(2000), opened_at=NOW, tags=tags)  # fmt: skip


def circuit(lower: str, upper: str) -> CircuitLimits:
    return CircuitLimits(lower=D(lower), upper=D(upper))
