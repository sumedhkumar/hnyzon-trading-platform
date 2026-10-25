"""The PRD section 9 product KPIs and the Phase 1 exit criteria, computed from what the system already stored.

Nothing here is a target the product promises: ``safety`` values must be exactly zero / one hundred percent, ``quality`` and ``efficiency`` are
reported as measured ("AI-filtered expectancy vs baseline: reported, no target promised"), and ``engagement`` / ``teaching`` items that need a
population of people are marked as not measurable on a single installation instead of being invented.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select

from app.core.interfaces import Clock
from app.memory.analytics import AnalyticsService
from app.memory.journal_check import check_chains
from app.platform.db.models import (
    AuditLogRow,
    CalibrationSnapshotRow,
    DecisionRow,
    NotificationLogRow,
    OrderIntentRow,
    RiskDecisionRow,
    Strategy,
    TriggerEventRow,
    WeeklyReviewRow,
)
from app.platform.db.session import Database

PHASE1_MIN_WEEKS = 8
PHASE1_MIN_COMPLETE_PERCENT = 90.0


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))]


@dataclass(frozen=True)
class Criterion:
    id: str
    label: str
    met: bool | None  # None: cannot be judged from the data (named in detail)
    detail: str


class KpiService:
    def __init__(self, db: Database, clock: Clock, analytics: AnalyticsService) -> None:
        self._db, self._clock, self._analytics = db, clock, analytics

    async def report(self, tenant_id: uuid.UUID, since: datetime | None = None) -> dict[str, Any]:
        safety = await self._safety(tenant_id, since)
        quality = await self._quality(tenant_id, since)
        efficiency = await self._efficiency(tenant_id, since)
        engagement = await self._engagement(tenant_id)
        return {
            "generated_at": self._clock.now().isoformat(),
            "since": since.isoformat() if since else None,
            "safety": safety,
            "quality": quality,
            "efficiency": efficiency,
            "engagement": engagement,
            "teaching": {
                "measurable": False,
                "note": "students completing segments and modules rebuilt from prompts are tracked by the course, not by the platform",
            },
            "phase1_exit": [c.__dict__ for c in self._phase1(safety, quality, engagement)],
        }

    # ---- safety ---------------------------------------------------------------------------------------------------------------------------
    async def _safety(self, tenant_id: uuid.UUID, since: datetime | None) -> dict[str, Any]:
        async with self._db.session(tenant_id) as s:
            intents = (await s.execute(select(OrderIntentRow))).scalars().all()
            risks = {r.decision_id: r for r in (await s.execute(select(RiskDecisionRow))).scalars()}
            engagements = (
                await s.execute(
                    select(func.count())
                    .select_from(AuditLogRow)
                    .where(AuditLogRow.action == "kill_switch.engage")
                )
            ).scalar_one()
            sweeps = (
                (
                    await s.execute(
                        select(AuditLogRow.after).where(AuditLogRow.action == "kill_switch.sweep")
                    )
                )
                .scalars()
                .all()
            )
            mismatches = (
                await s.execute(
                    select(func.count())
                    .select_from(NotificationLogRow)
                    .where(NotificationLogRow.event_type == "reconciliation_mismatch")
                )
            ).scalar_one()
        outside = [
            str(i.id)
            for i in intents
            if (r := risks.get(i.decision_id)) is None
            or r.action not in ("approve", "reduce")
            or i.qty > r.size
        ]
        failed_sweeps = [a for a in sweeps if a and (a.get("failed") or a.get("brokers_failed"))]
        return {
            "orders_outside_limits": {
                "value": len(outside),
                "of": len(intents),
                "ids": outside[:20],
                "target": 0,
            },
            "kill_switch": {
                "engagements": int(engagements),
                "sweeps": len(sweeps),
                "sweeps_with_failures": len(failed_sweeps),
                "success_rate_percent": 100.0
                if not sweeps
                else round(100.0 * (len(sweeps) - len(failed_sweeps)) / len(sweeps), 2),
                "target": 100.0,
            },
            "reconciliation": {
                "mismatch_alerts": int(mismatches),
                "note": "each alert pauses the strategy or is corrected on the next pass; resolution time is in the audit log",
            },
        }

    # ---- quality ----------------------------------------------------------------------------------------------------------------------------
    async def _quality(self, tenant_id: uuid.UUID, since: datetime | None) -> dict[str, Any]:
        chains = await check_chains(self._db, tenant_id, since)
        ab = await self._analytics.ab(tenant_id, None, since)
        async with self._db.session(tenant_id) as s:
            rows = (
                await s.execute(
                    select(CalibrationSnapshotRow, Strategy.name)
                    .join(Strategy, Strategy.id == CalibrationSnapshotRow.strategy_id)
                    .order_by(CalibrationSnapshotRow.computed_at)
                )
            ).all()
        latest: dict[uuid.UUID, tuple[CalibrationSnapshotRow, str]] = {}
        history: dict[uuid.UUID, list[str]] = {}
        for snap, name in rows:
            latest[snap.strategy_id] = (snap, name)
            if snap.ece is not None:
                history.setdefault(snap.strategy_id, []).append(format(snap.ece, "f"))
        return {
            "complete_reasoning_percent": {
                "value": chains.percent,
                "decisions": chains.total,
                "complete": chains.complete,
                "target": PHASE1_MIN_COMPLETE_PERCENT,
            },
            "calibration": [
                {
                    "strategy": name,
                    "status": snap.status,
                    "samples": snap.samples,
                    "ece": format(snap.ece, "f") if snap.ece is not None else None,
                    "ece_history": history.get(sid, [])[-12:],
                }
                for sid, (snap, name) in latest.items()
            ],
            "ai_vs_baseline": {
                "summary": ab.summary,
                "ai_trades": ab.ai.trades,
                "baseline_trades": ab.baseline.trades,
                "delta_expectancy_r": format(ab.delta_expectancy_r, "f")
                if ab.delta_expectancy_r is not None
                else None,
                "skipped": ab.skipped.verdict(),
                "target": "none promised: reported only",
            },
        }

    # ---- efficiency -------------------------------------------------------------------------------------------------------------------------
    async def _efficiency(self, tenant_id: uuid.UUID, since: datetime | None) -> dict[str, Any]:
        cost = await self._analytics.costs(tenant_id, since)
        async with self._db.session(tenant_id) as s:
            q = select(TriggerEventRow.received_at, DecisionRow.created_at).join(
                DecisionRow, DecisionRow.trigger_id == TriggerEventRow.id
            )
            if since is not None:
                q = q.where(DecisionRow.created_at >= since)
            pairs = (await s.execute(q)).all()
        latencies = [(done - received).total_seconds() for received, done in pairs]
        return {
            "llm_cost_per_judged_trigger_usd": format(cost.per_signal_usd, "f")
            if cost.per_signal_usd is not None
            else None,
            "llm_total_usd": format(cost.total_usd, "f"),
            "unpriced_llm_calls": cost.unpriced_calls,
            "decisions": cost.decisions,
            "trigger_to_decision_seconds": {
                "p50": percentile(latencies, 0.5),
                "p95": percentile(latencies, 0.95),
                "samples": len(latencies),
                "budget_p95": 45.0,
            },
            "note": "latency here is stored-timestamp based (arrival to recorded decision); scripts/loadtest.py measures it under load",
        }

    # ---- engagement -------------------------------------------------------------------------------------------------------------------------
    async def _engagement(self, tenant_id: uuid.UUID) -> dict[str, Any]:
        async with self._db.session(tenant_id) as s:
            states = [row[0] for row in (await s.execute(select(Strategy.state))).all()]
            reviews = (
                await s.execute(select(func.count()).select_from(WeeklyReviewRow))
            ).scalar_one()
            first = (await s.execute(select(func.min(DecisionRow.created_at)))).scalar_one()
            changes = (
                await s.execute(
                    select(AuditLogRow.before, AuditLogRow.after).where(
                        AuditLogRow.action == "strategy.state_changed"
                    )
                )
            ).all()
        went_live = [a for _, a in changes if a and a.get("state") == "live"]
        from_paper = [
            b
            for b, a in changes
            if a and a.get("state") == "live" and b and b.get("state") == "paper"
        ]
        weeks = ((self._clock.now() - first).total_seconds() / (7 * 86400)) if first else 0.0
        return {
            "strategies": {s_: states.count(s_) for s_ in sorted(set(states))},
            "weeks_of_use": round(weeks, 1),
            "weekly_reviews": int(reviews),
            "promotions_to_live": len(went_live),
            "promotions_that_came_from_paper_percent": 100.0
            if not went_live
            else round(100.0 * len(from_paper) / len(went_live), 2),
            "weekly_active_users": {
                "measurable": False,
                "note": "a single installation has one owner; the population KPI needs the managed edition",
            },
        }

    # ---- Phase 1 exit ---------------------------------------------------------------------------------------------------------------------------
    @staticmethod
    def _phase1(
        safety: dict[str, Any], quality: dict[str, Any], engagement: dict[str, Any]
    ) -> list[Criterion]:
        outside = safety["orders_outside_limits"]["value"]
        sweeps_bad = safety["kill_switch"]["sweeps_with_failures"]
        complete = quality["complete_reasoning_percent"]
        weeks = engagement["weeks_of_use"]
        decisions = complete["decisions"]
        return [
            Criterion(
                "weeks",
                f"{PHASE1_MIN_WEEKS} weeks of use",
                weeks >= PHASE1_MIN_WEEKS,
                f"{weeks} weeks since the first decision",
            ),
            Criterion(
                "incidents",
                "0 safety incidents",
                outside == 0 and sweeps_bad == 0,
                f"{outside} orders outside limits, {sweeps_bad} kill-switch sweeps with failures (incidents outside the platform's own records are for the operator to attest)",
            ),
            Criterion(
                "calibration",
                "calibration dashboard working",
                bool(quality["calibration"]),
                f"{len(quality['calibration'])} strategy calibration snapshot(s)",
            ),
            Criterion(
                "ab",
                "A/B dashboard working",
                quality["ai_vs_baseline"]["baseline_trades"] > 0
                or quality["ai_vs_baseline"]["ai_trades"] > 0,
                quality["ai_vs_baseline"]["summary"],
            ),
            Criterion(
                "reasoning",
                f"{PHASE1_MIN_COMPLETE_PERCENT:g}% of decisions have a complete reason chain",
                (complete["value"] >= PHASE1_MIN_COMPLETE_PERCENT) if decisions else None,
                f"{complete['value']}% of {decisions} decision(s)",
            ),
        ]
