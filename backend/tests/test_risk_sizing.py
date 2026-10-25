"""FR-M6-01: sizing matches hand calculations for one instrument per venue; rounding is always down."""

from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.core.enums import RiskAction, Venue
from app.risk.engine import assess
from app.risk.sizing import ceil_to, floor_to, loss_per_unit, quantize_size, raw_size
from tests.risk_rig import MASTER, bybit_btc, dhan_nifty, dhan_reliance, limits, mt5_gold

D = Decimal


def test_golden_sizing_per_venue() -> None:
    """Hand calculations (intraday: stop = 1.5 x ATR, risk 1% of equity):

    MT5 XAUUSD   equity 10,000 USD, ATR 5.5   -> stop 8.25 = 825 ticks x 1 USD = 825/lot;  100/825 = 0.1212 -> 0.12 lots
    Dhan RELIANCE equity 1,000,000 INR, ATR 12 -> stop 18.00 = 360 ticks x 0.05 = 18/share; 10,000/18 = 555.5 -> 555 shares
    Dhan NIFTY-FUT equity 2,000,000 INR, ATR 120 -> stop 180 = 3,600 ticks x 3.75 = 13,500/lot; 20,000/13,500 = 1.48 -> 1 lot
    Bybit BTCUSDT equity 10,000 USDT, ATR 200  -> stop 300 = 3,000 ticks x 0.1 = 300/coin; 100/300 = 0.333 -> 0.333 BTC
    """
    cases = [
        (mt5_gold(), limits("XAUUSD"), D("0.12"), D("99.00"), D("1991.75"), D("2016.5")),
        (dhan_reliance(), limits("NSE:RELIANCE"), D("555"), D("9990"), D("2882.10"), D("2936.10")),
        (dhan_nifty(), limits("NSE:NIFTY-FUT"), D("1"), D("13500"), D("23820.00"), D("24360.00")),
        (bybit_btc(), limits("BTCUSDT"), D("0.333"), D("99.9"), D("79700.0"), D("80600.0")),
    ]
    for inputs, lim, size, risk, sl, tp in cases:
        d = assess(inputs, lim)
        assert d.action is RiskAction.APPROVE, [r.detail for r in d.reasons if r.outcome == "veto"]
        assert (d.size, d.risk_amount, d.sl, d.tp) == (size, risk, sl, tp), inputs.instrument
        assert d.risk_amount is not None and d.risk_pct_used is not None
        assert d.risk_pct_used <= D("1.0")  # never above the 1% asked for
        assert d.entry_price == inputs.snapshot.candles[-1].close  # type: ignore[union-attr]


def test_floor_and_ceil_to_step() -> None:
    assert floor_to(D("0.129"), D("0.01")) == D("0.12") and ceil_to(D("0.121"), D("0.01")) == D(
        "0.13"
    )
    assert floor_to(D("5"), D("1")) == D(5) and ceil_to(D("5"), D("1")) == D(5)
    assert floor_to(D("2000.07"), D("0.05")) == D("2000.05") and ceil_to(
        D("2000.07"), D("0.05")
    ) == D("2000.10")


def test_loss_per_unit_and_raw_size() -> None:
    spec = MASTER.resolve("XAUUSD", Venue.MT5)
    assert loss_per_unit(D("8.25"), spec) == D("825")
    assert raw_size(D(100), D(825)).quantize(D("0.0001")) == D("0.1212")
    assert (
        raw_size(D(100), D(0)) == 0 and raw_size(D(100), D(-1)) == 0
    )  # degenerate stop never explodes the size


def test_quantize_clamps_to_max_and_returns_zero_below_minimum() -> None:
    spec = MASTER.resolve("XAUUSD", Venue.MT5)  # step 0.01, min 0.01, max 100
    assert quantize_size(D("0.129"), spec) == D("0.12")
    assert (
        quantize_size(D("0.009"), spec) == 0
    )  # below the minimum lot: refuse, never round UP into more risk
    assert quantize_size(D("5000"), spec) == D(100)  # clamped to the venue maximum
    assert quantize_size(D("100.009"), spec) == D(100)


@settings(max_examples=150, deadline=None)
@given(
    equity=st.decimals(min_value="1000", max_value="5000000", places=2),
    risk_pct=st.decimals(min_value="0.1", max_value="2", places=2),
    stop=st.decimals(min_value="0.5", max_value="500", places=2),
)
def test_size_never_exceeds_the_risk_budget_and_is_monotonic(
    equity: Decimal, risk_pct: Decimal, stop: Decimal
) -> None:
    spec = MASTER.resolve("XAUUSD", Venue.MT5)
    per_unit = loss_per_unit(stop, spec)
    risk_amount = equity * risk_pct / 100
    size = quantize_size(raw_size(risk_amount, per_unit), spec)
    assert (
        size >= 0 and size * per_unit <= risk_amount
    )  # THE invariant: rounding down means <= budget
    assert size % spec.lot_step == 0
    bigger = quantize_size(raw_size(risk_amount * 2, per_unit), spec)
    assert bigger >= size  # monotonic in equity
    wider = quantize_size(raw_size(risk_amount, loss_per_unit(stop * 2, spec)), spec)
    assert wider <= size  # a wider stop never increases size


def test_hard_cap_is_enforced_even_if_limits_are_loosened_in_code() -> None:
    d = assess(mt5_gold(), limits("XAUUSD", risk_pct=D("2"), user_max_risk_pct=D("2")))
    assert d.risk_pct_used is not None and d.risk_pct_used <= D("2")
    assert d.action is RiskAction.APPROVE and d.size == D("0.24")  # 200 / 825 = 0.2424 -> 0.24
    with pytest.raises(ValueError, match="hard cap"):
        limits("XAUUSD", user_max_risk_pct=D("2.5"))
