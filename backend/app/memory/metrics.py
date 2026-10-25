"""The metrics catalog (FR-M8-07), pure and Decimal-exact where money/R is involved.

Everything is computed from ``TradeRecord`` values so the same code serves the dashboard, the weekly review, the A/B table
and the backtest report. Definitions are fixed and documented in ``docs/metrics.md``:

* R-multiple = (net P&L) / (money risked at the stop); win/loss/breakeven by the platform's ``BREAKEVEN_R`` band;
* expectancy = mean R per trade; profit factor = sum(R of winners) / |sum(R of losers)| (None when there are no losers);
* Sharpe-like = mean(R) / stdev(R) per trade (NOT annualised, NOT comparable with fund Sharpe ratios; None below 2 trades);
* max drawdown = largest peak-to-trough fall of the cumulative-R curve, in R.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from app.execution.outcomes import BREAKEVEN_R

ZERO = Decimal(0)


@dataclass(frozen=True)
class TradeRecord:
    trade_id: str  # decision id (executed trades) or baseline id
    strategy: str
    instrument: str
    direction: str
    opened_at: datetime
    closed_at: datetime
    r: Decimal
    pnl: Decimal
    fees: Decimal = ZERO
    session: str | None = None
    skill_versions: tuple[str, ...] = ()
    ai_reviewed: bool = True
    confidence: int | None = None

    @property
    def hold_seconds(self) -> float:
        return max(0.0, (self.closed_at - self.opened_at).total_seconds())

    @property
    def hour(self) -> int:
        return self.opened_at.hour


@dataclass(frozen=True)
class Metrics:
    trades: int = 0
    wins: int = 0
    losses: int = 0
    breakeven: int = 0
    win_rate: Decimal | None = None
    expectancy_r: Decimal | None = None
    avg_win_r: Decimal | None = None
    avg_loss_r: Decimal | None = None
    profit_factor: Decimal | None = None
    sharpe_like: Decimal | None = None
    max_drawdown_r: Decimal = ZERO
    total_r: Decimal = ZERO
    total_pnl: Decimal = ZERO
    total_fees: Decimal = ZERO
    avg_hold_seconds: float | None = None
    warnings: tuple[str, ...] = field(default=())

    def as_dict(self) -> dict[str, object]:
        return {k: (str(v) if isinstance(v, Decimal) else v) for k, v in self.__dict__.items()}


def max_drawdown(rs: Iterable[Decimal]) -> Decimal:
    peak = cumulative = worst = ZERO
    for r in rs:
        cumulative += r
        peak = max(peak, cumulative)
        worst = max(worst, peak - cumulative)
    return worst


def _q(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.0001"))


def compute(records: Sequence[TradeRecord], *, min_sample: int = 30) -> Metrics:
    n = len(records)
    if n == 0:
        return Metrics(warnings=("no trades",))
    ordered = sorted(records, key=lambda r: r.closed_at)
    wins = [r for r in ordered if r.r >= BREAKEVEN_R]
    losses = [r for r in ordered if r.r <= -BREAKEVEN_R]
    total_r = sum((r.r for r in ordered), ZERO)
    gross_win = sum((r.r for r in wins), ZERO)
    gross_loss = -sum((r.r for r in losses), ZERO)
    mean = total_r / n
    sharpe: Decimal | None = None
    if n >= 2:
        variance = sum(((r.r - mean) ** 2 for r in ordered), ZERO) / (n - 1)
        std = Decimal(str(math.sqrt(float(variance))))
        sharpe = _q(mean / std) if std > 0 else None
    warnings = (
        (f"small sample ({n} < {min_sample}): treat every figure as anecdotal",)
        if n < min_sample
        else ()
    )
    return Metrics(
        trades=n, wins=len(wins), losses=len(losses), breakeven=n - len(wins) - len(losses),
        win_rate=_q(Decimal(len(wins)) / n), expectancy_r=_q(mean),
        avg_win_r=_q(gross_win / len(wins)) if wins else None, avg_loss_r=_q(-gross_loss / len(losses)) if losses else None,
        profit_factor=_q(gross_win / gross_loss) if gross_loss > 0 else None, sharpe_like=sharpe,
        max_drawdown_r=_q(max_drawdown(r.r for r in ordered)), total_r=_q(total_r),
        total_pnl=sum((r.pnl for r in ordered), ZERO), total_fees=sum((r.fees for r in ordered), ZERO),
        avg_hold_seconds=sum(r.hold_seconds for r in ordered) / n, warnings=warnings,
    )  # fmt: skip


GROUPS: dict[str, Callable[[TradeRecord], Iterable[str]]] = {
    "hour": lambda r: [f"{r.hour:02d}"],
    "session": lambda r: [r.session or "unknown"],
    "instrument": lambda r: [r.instrument],
    "strategy": lambda r: [r.strategy],
    "direction": lambda r: [r.direction],
    "skill_version": lambda r: (
        list(r.skill_versions) or ["none"]
    ),  # a trade counts under every skill version it used
    "ai_reviewed": lambda r: ["ai" if r.ai_reviewed else "rules_only"],
}


def group_by(
    records: Sequence[TradeRecord], key: str, *, min_sample: int = 30
) -> dict[str, Metrics]:
    if key not in GROUPS:
        raise KeyError(f"unknown grouping {key!r}; choose from {sorted(GROUPS)}")
    buckets: dict[str, list[TradeRecord]] = defaultdict(list)
    for record in records:
        for label in GROUPS[key](record):
            buckets[label].append(record)
    return {label: compute(rs, min_sample=min_sample) for label, rs in sorted(buckets.items())}


def equity_curve(records: Sequence[TradeRecord]) -> list[tuple[datetime, Decimal, Decimal]]:
    """(time, cumulative R, cumulative P&L) after each close, oldest first: the per-strategy paper/live curve (FR-M9-06)."""
    out: list[tuple[datetime, Decimal, Decimal]] = []
    r_total = pnl_total = ZERO
    for rec in sorted(records, key=lambda x: x.closed_at):
        r_total += rec.r
        pnl_total += rec.pnl
        out.append((rec.closed_at, _q(r_total), pnl_total))
    return out
