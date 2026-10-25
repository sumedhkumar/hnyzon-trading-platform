"""Analytics over the decision journal (FR-M8-05/07/08/09): metrics, A/B (rules vs AI), skipped-trade analysis, costs, export.

* ``ai_trades``      closed trades the AI-filtered system actually took (outcomes written by the reconciler);
* ``baseline_trades`` the rules-only counterfactual for every directional trigger, resolved from the real price path;
* A/B compares the two honestly: same engine, same limits, and the SKIPPED set shows whether the AI avoided losers or
  winners (net R saved by saying no). Small samples are labelled, never hidden.
"""

from __future__ import annotations

import csv
import io
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select

from app.memory.metrics import GROUPS, Metrics, TradeRecord, compute, equity_curve, group_by
from app.platform.db.models import (
    BaselineResultRow,
    DecisionRow,
    LlmUsage,
    OrderIntentRow,
    OutcomeRow,
    PositionRecord,
    Strategy,
)
from app.platform.db.session import Database

ZERO = Decimal(0)


@dataclass(frozen=True)
class SkippedAnalysis:
    """Rules-only trades the AI declined, measured afterwards (FR-M8-05)."""

    n: int
    avoided_losers: int
    missed_winners: int
    net_r_saved: Decimal  # positive: saying no saved R; negative: the AI skipped net winners

    def verdict(self) -> str:
        if self.n == 0:
            return "the AI has not skipped any resolved trade yet"
        if self.net_r_saved > 0:
            return f"skipping {self.n} trades saved {self.net_r_saved} R ({self.avoided_losers} losers avoided, {self.missed_winners} winners missed)"
        return f"skipping {self.n} trades cost {-self.net_r_saved} R ({self.missed_winners} winners missed, {self.avoided_losers} losers avoided)"


@dataclass(frozen=True)
class ABReport:
    ai: Metrics
    baseline: Metrics
    skipped: SkippedAnalysis
    delta_expectancy_r: Decimal | None
    summary: str


@dataclass(frozen=True)
class CostAnalytics:
    total_usd: Decimal
    unpriced_calls: int
    decisions: int
    executed_trades: int
    per_signal_usd: Decimal | None
    per_executed_trade_usd: Decimal | None
    per_r_earned_usd: (
        Decimal | None
    )  # None when no positive R was earned (cost per R is meaningless then)
    total_r: Decimal


def ab_report(
    ai: list[TradeRecord],
    baseline: list[TradeRecord],
    declined: list[TradeRecord],
    *,
    min_sample: int = 30,
) -> ABReport:
    m_ai, m_base = compute(ai, min_sample=min_sample), compute(baseline, min_sample=min_sample)
    losers = [t for t in declined if t.r <= 0]
    winners = [t for t in declined if t.r > 0]
    skipped = SkippedAnalysis(
        len(declined), len(losers), len(winners), -sum((t.r for t in declined), ZERO)
    )
    delta = (
        (m_ai.expectancy_r - m_base.expectancy_r)
        if m_ai.expectancy_r is not None and m_base.expectancy_r is not None
        else None
    )
    if delta is None:
        text = "not enough closed trades on both sides to compare"
    else:
        sign = "better" if delta > 0 else "worse" if delta < 0 else "equal"
        thin = (
            " (small samples: not significant)"
            if m_ai.trades < min_sample or m_base.trades < min_sample
            else ""
        )
        text = f"AI-filtered expectancy is {sign} than rules-only by {abs(delta)} R/trade ({m_ai.trades} vs {m_base.trades} trades){thin}"
    return ABReport(m_ai, m_base, skipped, delta, text)


class AnalyticsService:
    def __init__(self, db: Database) -> None:
        self._db = db

    # ---- record builders -------------------------------------------------------------------------------------
    async def ai_trades(
        self,
        tenant_id: uuid.UUID,
        strategy_id: uuid.UUID | None = None,
        since: datetime | None = None,
    ) -> list[TradeRecord]:
        async with self._db.session(tenant_id) as s:
            q = (
                select(OutcomeRow, DecisionRow, PositionRecord, Strategy.name)
                .join(DecisionRow, DecisionRow.id == OutcomeRow.decision_id)
                .join(PositionRecord, PositionRecord.decision_id == DecisionRow.id)
                .join(Strategy, Strategy.id == DecisionRow.strategy_id)
            )
            if strategy_id is not None:
                q = q.where(DecisionRow.strategy_id == strategy_id)
            if since is not None:
                q = q.where(OutcomeRow.closed_at >= since)
            rows = (await s.execute(q.order_by(OutcomeRow.closed_at))).all()
        return [
            TradeRecord(
                trade_id=str(d.id),
                strategy=name,
                instrument=p.instrument,
                direction=p.side,
                opened_at=p.opened_at,
                closed_at=o.closed_at,
                r=o.r_multiple,
                pnl=o.pnl,
                fees=o.fees or ZERO,
                session=_session(d),
                skill_versions=_skills(d),
                ai_reviewed=d.ai_reviewed,
                confidence=d.confidence,
            )  # fmt: skip
            for o, d, p, name in rows
        ]

    async def baseline_trades(
        self, tenant_id: uuid.UUID, strategy_id: uuid.UUID | None = None, since: datetime | None = None, *, declined_only: bool = False
    ) -> list[TradeRecord]:  # fmt: skip
        async with self._db.session(tenant_id) as s:
            q = (
                select(BaselineResultRow, DecisionRow, Strategy.name)
                .join(DecisionRow, DecisionRow.id == BaselineResultRow.decision_id)
                .join(Strategy, Strategy.id == DecisionRow.strategy_id)
                .where(
                    BaselineResultRow.would_take.is_(True),
                    BaselineResultRow.resolved_at.is_not(None),
                )
            )
            if declined_only:
                q = q.where(DecisionRow.take.is_(False))
            if strategy_id is not None:
                q = q.where(DecisionRow.strategy_id == strategy_id)
            if since is not None:
                q = q.where(BaselineResultRow.resolved_at >= since)
            rows = (await s.execute(q.order_by(BaselineResultRow.resolved_at))).all()
        return [
            TradeRecord(
                trade_id=str(b.id),
                strategy=name,
                instrument=b.instrument or "",
                direction=b.direction or "",
                opened_at=b.opened_at or b.resolved_at,
                closed_at=b.resolved_at,
                r=b.r_multiple or ZERO,
                pnl=b.pnl or ZERO,
                session=_session(d),
                skill_versions=_skills(d),
                ai_reviewed=False,
                confidence=None,
            )  # fmt: skip
            for b, d, name in rows
            if b.resolved_at is not None and b.opened_at is not None
        ]

    # ---- reports ---------------------------------------------------------------------------------------------------------
    async def metrics(
        self,
        tenant_id: uuid.UUID,
        strategy_id: uuid.UUID | None = None,
        *,
        group: str | None = None,
        since: datetime | None = None,
        min_sample: int = 30,
    ) -> dict[str, Metrics]:
        trades = await self.ai_trades(tenant_id, strategy_id, since)
        return (
            group_by(trades, group, min_sample=min_sample)
            if group
            else {"all": compute(trades, min_sample=min_sample)}
        )

    async def ab(
        self,
        tenant_id: uuid.UUID,
        strategy_id: uuid.UUID | None = None,
        since: datetime | None = None,
        *,
        min_sample: int = 30,
    ) -> ABReport:
        ai = await self.ai_trades(tenant_id, strategy_id, since)
        baseline = await self.baseline_trades(tenant_id, strategy_id, since)
        declined = await self.baseline_trades(tenant_id, strategy_id, since, declined_only=True)
        return ab_report(ai, baseline, declined, min_sample=min_sample)

    async def equity_curve(
        self, tenant_id: uuid.UUID, strategy_id: uuid.UUID
    ) -> list[tuple[datetime, Decimal, Decimal]]:
        """Per-strategy cumulative R and P&L (FR-M9-06): the paper/live curve of ONE strategy, independent of the account."""
        return equity_curve(await self.ai_trades(tenant_id, strategy_id))

    async def costs(
        self,
        tenant_id: uuid.UUID,
        since: datetime | None = None,
        strategy_id: uuid.UUID | None = None,
    ) -> CostAnalytics:
        async with self._db.session(tenant_id) as s:
            uq = select(LlmUsage.cost_usd, LlmUsage.decision_id)
            dq = select(DecisionRow.id)
            if since is not None:
                uq, dq = (
                    uq.where(LlmUsage.created_at >= since),
                    dq.where(DecisionRow.created_at >= since),
                )
            if strategy_id is not None:
                dq = dq.where(DecisionRow.strategy_id == strategy_id)
            usage = (await s.execute(uq)).all()
            decisions = {row[0] for row in (await s.execute(dq)).all()}
            executed = {
                row[0] for row in (await s.execute(select(OrderIntentRow.decision_id))).all()
            } & decisions
        scoped = [c for c, did in usage if strategy_id is None or did in decisions]
        total = sum((c for c in scoped if c is not None), ZERO)
        trades = [t for t in await self.ai_trades(tenant_id, strategy_id, since)]
        total_r = sum((t.r for t in trades), ZERO)
        return CostAnalytics(
            total_usd=total, unpriced_calls=sum(1 for c in scoped if c is None), decisions=len(decisions), executed_trades=len(executed),
            per_signal_usd=(total / len(decisions)) if decisions else None,
            per_executed_trade_usd=(total / len(executed)) if executed else None,
            per_r_earned_usd=(total / total_r) if total_r > 0 else None, total_r=total_r,
        )  # fmt: skip


def _session(d: DecisionRow) -> str | None:
    features = (d.verdict or {}).get("features") or {}
    value = features.get("session")
    return str(value) if value else None


def _skills(d: DecisionRow) -> tuple[str, ...]:
    return tuple(
        f"{s['slug']}@{s['version']}"
        for s in (d.skill_versions or [])
        if isinstance(s, dict) and "slug" in s
    )


# ---- export (FR-M8-09) -------------------------------------------------------------------------------------------------------
EXPORT_COLUMNS = (
    "decision_id", "created_at", "strategy", "instrument", "take", "confidence", "ai_reviewed", "block_reason", "prompt_version", "model_id",
    "skill_versions", "risk_action", "risk_size", "outcome", "r_multiple", "pnl", "fees",
)  # fmt: skip


async def export_rows(
    db: Database, tenant_id: uuid.UUID, since: datetime | None = None
) -> list[dict[str, object]]:
    from app.platform.db.models import RiskDecisionRow

    async with db.session(tenant_id) as s:
        q = (
            select(DecisionRow, Strategy.name, Strategy.instrument)
            .join(Strategy, Strategy.id == DecisionRow.strategy_id)
            .order_by(DecisionRow.created_at)
        )
        if since is not None:
            q = q.where(DecisionRow.created_at >= since)
        decisions = (await s.execute(q)).all()
        risks = {r.decision_id: r for r in (await s.execute(select(RiskDecisionRow))).scalars()}
        outcomes = {o.decision_id: o for o in (await s.execute(select(OutcomeRow))).scalars()}
    out: list[dict[str, object]] = []
    for d, name, instrument in decisions:
        r, o = risks.get(d.id), outcomes.get(d.id)
        out.append({
            "decision_id": str(d.id), "created_at": d.created_at.isoformat(), "strategy": name, "instrument": instrument, "take": d.take,
            "confidence": d.confidence, "ai_reviewed": d.ai_reviewed, "block_reason": d.block_reason or "", "prompt_version": d.prompt_version or "",
            "model_id": d.model_id or "", "skill_versions": ";".join(_skills(d)), "risk_action": r.action if r else "", "risk_size": str(r.size) if r else "",
            "outcome": o.result if o else "", "r_multiple": str(o.r_multiple) if o else "", "pnl": str(o.pnl) if o else "", "fees": str(o.fees) if o and o.fees is not None else "",
        })  # fmt: skip
    return out


def to_csv(rows: Iterable[dict[str, object]]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(EXPORT_COLUMNS), lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: _csv_safe(row.get(k, "")) for k in EXPORT_COLUMNS})
    return buffer.getvalue()


def _csv_safe(value: object) -> object:
    """Neutralise spreadsheet formula injection: a cell starting with = + - @ is prefixed with an apostrophe."""
    text = str(value) if value is not None else ""
    return (
        "'" + text
        if text[:1] in ("=", "+", "@") or (text[:1] == "-" and not _is_number(text))
        else value
    )


def _is_number(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


def to_parquet(rows: list[dict[str, object]], path: str) -> bool:
    """Parquet when ``pyarrow`` is installed (optional extra); returns False when it is not."""
    try:
        import pyarrow as pa  # type: ignore[import-not-found,unused-ignore]
        import pyarrow.parquet as pq  # type: ignore[import-not-found,unused-ignore]
    except ImportError:
        return False
    table = pa.Table.from_pylist(
        [{k: ("" if v is None else str(v)) for k, v in row.items()} for row in rows]
    )
    pq.write_table(table, path)
    return True


_ = GROUPS
