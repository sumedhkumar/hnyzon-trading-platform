"""Indicators vs hand-calculated values (workings in each docstring) plus invariants."""

from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from app.data import indicators as ind
from tests.builders import T0, candle

D = Decimal


def ds(*xs: object) -> list[Decimal]:
    return [D(str(x)) for x in xs]


def bar(h: str, low: str, c: str) -> object:
    return candle(high=D(h), low=D(low), close=D(c), open=D(c))


def close(a: Decimal | None, b: str, tol: str = "0.000001") -> bool:
    return a is not None and abs(a - D(b)) <= D(tol)


def test_sma() -> None:
    """[1,2,3,4,5], n=3 -> windows (1,2,3)=2, (2,3,4)=3, (3,4,5)=4."""
    assert ind.sma(ds(1, 2, 3, 4, 5), 3) == [None, None, D(2), D(3), D(4)]


def test_ema_linear_series() -> None:
    """n=3, k=0.5. seed=(1+2+3)/3=2; e3=(4-2)*.5+2=3; e4=(5-3)*.5+3=4."""
    assert ind.ema(ds(1, 2, 3, 4, 5), 3) == [None, None, D(2), D(3), D(4)]


def test_ema_general() -> None:
    """[10,12,11,13,15], n=3: seed=11; e3=(13-11)*.5+11=12; e4=(15-12)*.5+12=13.5."""
    assert ind.ema(ds(10, 12, 11, 13, 15), 3) == [None, None, D(11), D(12), D("13.5")]


def test_rsi_wilder() -> None:
    """closes 44,44.5,44.2,44.8,45.1,45.4 ; n=3.
    changes +.5 -.3 +.6 +.3 +.3 ; seed avg gain=(.5+0+.6)/3=.366667 avg loss=.1 -> RS=3.66667
    RSI3=100-100/4.66667=78.571429 ; next: g=.344444 l=.066667 -> 83.783784 ; next: g=.32963 l=.044444 -> 88.118812
    """
    r = ind.rsi(ds(44, "44.5", "44.2", "44.8", "45.1", "45.4"), 3)
    assert r[:3] == [None, None, None]
    assert close(r[3], "78.571429") and close(r[4], "83.783784") and close(r[5], "88.118812")


def test_rsi_edges() -> None:
    assert ind.rsi(ds(5, 5, 5, 5, 5), 3)[-1] == D(50)  # flat -> neutral
    assert ind.rsi(ds(1, 2, 3, 4, 5), 3)[-1] == D(100)  # only gains
    assert ind.rsi(ds(5, 4, 3, 2, 1), 3)[-1] == D(0)  # only losses
    assert ind.rsi(ds(1, 2), 14) == [None, None]  # not enough history


def test_atr_wilder() -> None:
    """bars (h,l,c): (10,8,9)(11,9,10)(12,9,11)(13,10,12)(12,10,11); n=3.
    TR: 2, max(2,2,0)=2, max(3,2,1)=3, max(3,2,1)=3, max(2,0,2)=2.
    ATR2=(2+2+3)/3=2.333333 ; ATR3=(2.333333*2+3)/3=2.555556 ; ATR4=(2.555556*2+2)/3=2.370370
    """
    bars = [bar("10", "8", "9"), bar("11", "9", "10"), bar("12", "9", "11"),
            bar("13", "10", "12"), bar("12", "10", "11")]  # fmt: skip
    a = ind.atr(bars, 3)  # type: ignore[arg-type]
    assert a[:2] == [None, None]
    assert close(a[2], "2.333333") and close(a[3], "2.555556") and close(a[4], "2.370370")


def test_true_range_gap_uses_previous_close() -> None:
    bars = [bar("10", "9", "9.5"), bar("14", "12", "13")]  # gap up: |14-9.5| = 4.5 beats 2
    assert ind.true_range(bars)[1] == D("4.5")  # type: ignore[arg-type]


def test_macd_constant_on_linear_series() -> None:
    """fast=2 slow=3 signal=2 on 1..6: ema2 lags by .5, ema3 by 1 -> line=.5 everywhere,
    signal=.5, histogram=0."""
    line, sig, hist = ind.macd(ds(1, 2, 3, 4, 5, 6), fast=2, slow=3, signal=2)
    assert line[:2] == [None, None] and line[2:] == [D("0.5")] * 4
    assert sig[3:] == [D("0.5")] * 3 and sig[:3] == [None] * 3
    assert hist[3:] == [D(0)] * 3


def test_macd_requires_fast_lt_slow() -> None:
    with pytest.raises(ValueError):
        ind.macd(ds(1, 2, 3), fast=5, slow=5)


def test_bollinger_population_sd() -> None:
    """[1..5], n=5, k=2: mean 3, pop var=(4+1+0+1+4)/5=2, sd=1.41421356 -> 0.17157288 / 5.82842712."""
    lo, mid, up = ind.bollinger(ds(1, 2, 3, 4, 5), 5)
    assert (lo[4], mid[4], up[4]) == (D("0.17157288"), D(3), D("5.82842712"))
    assert lo[:4] == [None] * 4


def test_invalid_period() -> None:
    with pytest.raises(ValueError):
        ind.sma(ds(1), 0)


def test_compute_set_reports_missing_history() -> None:
    candles = [candle(time=T0, close=D(100 + i % 7), high=D(102 + i % 7), low=D(98 + i % 7),
                      open=D(100)) for i in range(60)]  # fmt: skip
    present, missing = ind.compute_set(candles)
    names = {i.name for i in present}
    assert {"ema9", "rsi14", "atr14", "macd", "bb_mid"} <= names
    assert missing == ("ema200",)  # 60 bars < 200
    assert all(i.provenance.value == "live" for i in present)


prices = st.lists(
    st.decimals(min_value="0.01", max_value="100000", places=4), min_size=30, max_size=80
)


@settings(max_examples=60, deadline=None)
@given(prices)
def test_properties(xs: list[Decimal]) -> None:
    for v in ind.rsi(xs, 14):
        assert v is None or D(0) <= v <= D(100)
    e = ind.ema(xs, 10)
    for i, v in enumerate(e):
        if v is not None:
            w = xs[: i + 1]
            assert min(w) - D("0.00000001") <= v <= max(w) + D("0.00000001")
    lo, mid, up = ind.bollinger(xs, 20)
    for a, b, c in zip(lo, mid, up, strict=True):
        if a is not None and b is not None and c is not None:
            assert a <= b <= c
    assert ind.rsi(xs, 14) == ind.rsi(list(xs), 14)  # deterministic


@settings(max_examples=40, deadline=None)
@given(st.lists(st.tuples(st.decimals("1", "1000", places=2), st.decimals("0", "50", places=2)),
                min_size=20, max_size=40))  # fmt: skip
def test_atr_non_negative(rows: list[tuple[Decimal, Decimal]]) -> None:
    bars = [candle(open=c, close=c, high=c + spread, low=max(c - spread, D("0.01")))
            for c, spread in rows]  # fmt: skip
    for v in ind.atr(bars, 14):
        assert v is None or v >= 0
