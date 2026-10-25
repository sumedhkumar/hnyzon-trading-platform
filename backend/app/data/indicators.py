"""Pure, deterministic indicators on ``Decimal`` (FR-M1-03). No I/O, no clock, no floats.

Conventions (documented because vendors differ):
* EMA is seeded with the SMA of the first ``period`` values, multiplier ``2 / (period + 1)``.
* RSI and ATR use Wilder smoothing, seeded with the simple mean of the first ``period`` terms.
  True range of the first bar is ``high - low`` (no previous close).
* Bollinger uses the POPULATION standard deviation (ddof = 0), the classic definition.
* Warm-up positions are ``None``; results are quantised to 8 decimal places (half-even).
The "verified numbers" idea follows reference-repos/tradingagents/.../market_data_validator.py.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import ROUND_HALF_EVEN, Context, Decimal, localcontext

from app.core.models import Candle, Indicator

Series = list[Decimal | None]

_Q = Decimal("0.00000001")
_CTX = Context(prec=40)
ZERO = Decimal(0)
HUNDRED = Decimal(100)


def _q(x: Decimal) -> Decimal:
    return x.quantize(_Q, rounding=ROUND_HALF_EVEN)


def _check(period: int, n: int) -> None:
    if period < 1:
        raise ValueError("period must be >= 1")
    if n < 0:
        raise ValueError("negative length")


def sma(values: Sequence[Decimal], period: int) -> Series:
    _check(period, len(values))
    out: Series = [None] * len(values)
    with localcontext(_CTX):
        for i in range(period - 1, len(values)):
            out[i] = _q(sum(values[i - period + 1 : i + 1], ZERO) / period)
    return out


def ema(values: Sequence[Decimal], period: int) -> Series:
    _check(period, len(values))
    out: Series = [None] * len(values)
    if len(values) < period:
        return out
    with localcontext(_CTX):
        k = Decimal(2) / (period + 1)
        prev = sum(values[:period], ZERO) / period
        out[period - 1] = _q(prev)
        for i in range(period, len(values)):
            prev = (values[i] - prev) * k + prev  # keep full precision internally
            out[i] = _q(prev)
    return out


def rsi(closes: Sequence[Decimal], period: int = 14) -> Series:
    _check(period, len(closes))
    out: Series = [None] * len(closes)
    if len(closes) <= period:
        return out
    with localcontext(_CTX):
        changes = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
        gains = [max(c, ZERO) for c in changes]
        losses = [max(-c, ZERO) for c in changes]
        avg_gain = sum(gains[:period], ZERO) / period
        avg_loss = sum(losses[:period], ZERO) / period
        out[period] = _q(_rsi_value(avg_gain, avg_loss))
        for i in range(period, len(changes)):
            avg_gain = (avg_gain * (period - 1) + gains[i]) / period
            avg_loss = (avg_loss * (period - 1) + losses[i]) / period
            out[i + 1] = _q(_rsi_value(avg_gain, avg_loss))
    return out


def _rsi_value(avg_gain: Decimal, avg_loss: Decimal) -> Decimal:
    if avg_loss == 0:
        return Decimal(50) if avg_gain == 0 else HUNDRED  # flat series: neutral, not NaN
    rs = avg_gain / avg_loss
    return HUNDRED - HUNDRED / (1 + rs)


def true_range(candles: Sequence[Candle]) -> list[Decimal]:
    out: list[Decimal] = []
    for i, c in enumerate(candles):
        if i == 0:
            out.append(c.high - c.low)
        else:
            pc = candles[i - 1].close
            out.append(max(c.high - c.low, abs(c.high - pc), abs(c.low - pc)))
    return out


def atr(candles: Sequence[Candle], period: int = 14) -> Series:
    _check(period, len(candles))
    out: Series = [None] * len(candles)
    if len(candles) < period:
        return out
    with localcontext(_CTX):
        tr = true_range(candles)
        prev = sum(tr[:period], ZERO) / period
        out[period - 1] = _q(prev)
        for i in range(period, len(tr)):
            prev = (prev * (period - 1) + tr[i]) / period
            out[i] = _q(prev)
    return out


def macd(
    closes: Sequence[Decimal], fast: int = 12, slow: int = 26, signal: int = 9
) -> tuple[Series, Series, Series]:
    """Return (macd_line, signal_line, histogram), each aligned with ``closes``."""
    if fast >= slow:
        raise ValueError("fast period must be shorter than slow period")
    _check(signal, len(closes))
    fast_e, slow_e = ema(closes, fast), ema(closes, slow)
    line: Series = [None] * len(closes)
    first = slow - 1
    for i in range(first, len(closes)):
        f, s = fast_e[i], slow_e[i]
        line[i] = None if f is None or s is None else f - s
    sig: Series = [None] * len(closes)
    hist: Series = [None] * len(closes)
    defined = [(i, v) for i, v in enumerate(line) if v is not None]
    if len(defined) >= signal:
        sig_vals = ema([v for _, v in defined], signal)
        for (i, _), sv in zip(defined, sig_vals, strict=True):
            sig[i] = sv
            ml = line[i]
            hist[i] = None if sv is None or ml is None else _q(ml - sv)
    return line, sig, hist


def bollinger(
    closes: Sequence[Decimal], period: int = 20, k: Decimal = Decimal(2)
) -> tuple[Series, Series, Series]:
    """Return (lower, middle, upper). Population standard deviation."""
    _check(period, len(closes))
    lower: Series = [None] * len(closes)
    mid: Series = [None] * len(closes)
    upper: Series = [None] * len(closes)
    with localcontext(_CTX):
        for i in range(period - 1, len(closes)):
            window = closes[i - period + 1 : i + 1]
            mean = sum(window, ZERO) / period
            var = sum(((x - mean) ** 2 for x in window), ZERO) / period
            sd = var.sqrt()
            mid[i] = _q(mean)
            lower[i] = _q(mean - k * sd)
            upper[i] = _q(mean + k * sd)
    return lower, mid, upper


def last(series: Series) -> Decimal | None:
    for v in reversed(series):
        if v is not None:
            return v
    return None


DEFAULT_SET = ("ema9", "ema20", "ema50", "ema200", "rsi14", "atr14", "macd", "macd_signal",
               "macd_hist", "bb_lower", "bb_mid", "bb_upper")  # fmt: skip


def compute_set(candles: Sequence[Candle]) -> tuple[tuple[Indicator, ...], tuple[str, ...]]:
    """Latest value of the standard indicator set; returns (indicators, names_lacking_history)."""
    closes = [c.close for c in candles]
    macd_line, macd_sig, macd_hist = macd(closes)
    bb_lo, bb_mid, bb_up = bollinger(closes)
    values: dict[str, Decimal | None] = {
        "ema9": last(ema(closes, 9)),
        "ema20": last(ema(closes, 20)),
        "ema50": last(ema(closes, 50)),
        "ema200": last(ema(closes, 200)),
        "rsi14": last(rsi(closes, 14)),
        "atr14": last(atr(candles, 14)),
        "macd": last(macd_line),
        "macd_signal": last(macd_sig),
        "macd_hist": last(macd_hist),
        "bb_lower": last(bb_lo),
        "bb_mid": last(bb_mid),
        "bb_upper": last(bb_up),
    }
    present = tuple(Indicator(name=n, value=v) for n in DEFAULT_SET if (v := values[n]) is not None)
    missing = tuple(n for n in DEFAULT_SET if values[n] is None)
    return present, missing
