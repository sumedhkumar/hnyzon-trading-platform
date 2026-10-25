"""Walk-forward splits and overfit warnings (FR-M9-05, basic).

A strategy tuned on a period always looks good on that period. The honest question is how it does on data it was NOT tuned
on. ``walk_forward_windows`` cuts a date range into rolling (train, test) windows; ``assess_overfit`` compares the metrics of
the training part with the out-of-sample part and says, in words, when the gap is too large to trust.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from app.memory.metrics import Metrics, TradeRecord, compute

DEGRADATION_LIMIT = Decimal("0.5")  # out-of-sample expectancy below half of in-sample is suspicious


@dataclass(frozen=True)
class Window:
    train_start: datetime
    train_end: datetime
    test_start: datetime
    test_end: datetime


@dataclass(frozen=True)
class OverfitAssessment:
    warn: bool
    reasons: tuple[str, ...]
    in_sample: Metrics
    out_of_sample: Metrics


def walk_forward_windows(
    start: datetime, end: datetime, folds: int = 3, test_fraction: Decimal = Decimal("0.25")
) -> list[Window]:  # fmt: skip
    """``folds`` rolling windows, each trained on the preceding data and tested on the next slice (test windows never overlap)."""
    if folds < 1:
        raise ValueError("folds must be >= 1")
    if not (Decimal(0) < test_fraction < Decimal(1)):
        raise ValueError("test_fraction must be between 0 and 1")
    if end <= start:
        raise ValueError("end must be after start")
    total = end - start
    test_len = total * float(test_fraction) / folds
    train_len = total - test_len * folds
    if train_len <= timedelta(0):
        raise ValueError("the range is too short for this many folds")
    windows = []
    for i in range(folds):
        test_start = start + train_len + test_len * i
        windows.append(Window(start + test_len * i, test_start, test_start, test_start + test_len))
    return windows


def split_trades(
    trades: list[TradeRecord], window: Window
) -> tuple[list[TradeRecord], list[TradeRecord]]:  # fmt: skip
    train = [t for t in trades if window.train_start <= t.opened_at < window.train_end]
    test = [t for t in trades if window.test_start <= t.opened_at < window.test_end]
    return train, test


def assess_overfit(
    train: list[TradeRecord], test: list[TradeRecord], *, min_sample: int = 20
) -> OverfitAssessment:  # fmt: skip
    ins, oos = compute(train, min_sample=min_sample), compute(test, min_sample=min_sample)
    reasons: list[str] = []
    if oos.trades < min_sample:
        reasons.append(
            f"only {oos.trades} out-of-sample trades (< {min_sample}): the out-of-sample result is not reliable"
        )
    if ins.expectancy_r is not None and ins.expectancy_r > 0:
        if oos.expectancy_r is None:
            reasons.append("there is no out-of-sample result to compare with")
        elif oos.expectancy_r <= 0:
            reasons.append(
                f"expectancy is {ins.expectancy_r} R in-sample but {oos.expectancy_r} R out-of-sample"
            )
        elif oos.expectancy_r < ins.expectancy_r * DEGRADATION_LIMIT:
            reasons.append(
                f"out-of-sample expectancy ({oos.expectancy_r} R) is under half of in-sample ({ins.expectancy_r} R)"
            )
    if ins.max_drawdown_r > 0 and oos.max_drawdown_r > ins.max_drawdown_r * 2:
        reasons.append(
            f"out-of-sample drawdown ({oos.max_drawdown_r} R) is more than double in-sample ({ins.max_drawdown_r} R)"
        )
    return OverfitAssessment(bool(reasons), tuple(reasons), ins, oos)
