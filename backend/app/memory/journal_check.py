"""Reason-chain completeness (FR-M8-01 target: 95%+ of decisions fully explained).

A decision is COMPLETE when every stage it went through left its evidence:

* always: a non-empty trace and either a verdict or a block reason (nothing disappears silently);
* AI-reviewed (not an unavailable-AI fallback, which its trace and fallback flag explain): context hash, prompt version, model id, at least one successful analyst report, the skill-version list;
* AI said take and nothing blocked it: a risk-decision row;
* an order intent exists: the risk decision was an approval;
* the position closed: an outcome exists.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import select

from app.platform.db.models import (
    AgentReportRow,
    DecisionRow,
    OrderIntentRow,
    OutcomeRow,
    PositionRecord,
    RiskDecisionRow,
)
from app.platform.db.session import Database


@dataclass(frozen=True)
class ChainReport:
    total: int
    complete: int
    incomplete: list[tuple[uuid.UUID, tuple[str, ...]]] = field(default_factory=list)

    @property
    def percent(self) -> float:
        return 100.0 if self.total == 0 else round(100.0 * self.complete / self.total, 2)


async def check_chains(
    db: Database, tenant_id: uuid.UUID, since: datetime | None = None
) -> ChainReport:
    async with db.session(tenant_id) as s:
        q = select(DecisionRow)
        if since is not None:
            q = q.where(DecisionRow.created_at >= since)
        decisions = (await s.execute(q)).scalars().all()
        reports: dict[uuid.UUID, list[dict[str, object]]] = {}
        for r in (await s.execute(select(AgentReportRow))).scalars():
            reports.setdefault(r.decision_id, []).append(r.report)
        risks = {r.decision_id: r for r in (await s.execute(select(RiskDecisionRow))).scalars()}
        intents = {i.decision_id for i in (await s.execute(select(OrderIntentRow))).scalars()}
        outcomes = {o.decision_id for o in (await s.execute(select(OutcomeRow))).scalars()}
        closed = {
            p.decision_id
            for p in (
                await s.execute(select(PositionRecord).where(PositionRecord.status == "closed"))
            ).scalars()
        }
    incomplete: list[tuple[uuid.UUID, tuple[str, ...]]] = []
    for d in decisions:
        payload = d.verdict or {}
        missing: list[str] = []
        if not payload.get("trace"):
            missing.append("trace")
        if not payload.get("verdict") and not d.block_reason:
            missing.append("verdict_or_block_reason")
        ran_ai = (
            bool(d.context_hash) and d.ai_reviewed
        )  # an unavailable-AI fallback is explained by its trace + fallback flag
        if d.ai_reviewed and d.take and not ran_ai:
            missing.append("context_hash")
        if ran_ai:
            if not d.prompt_version:
                missing.append("prompt_version")
            if not d.model_id and not payload.get("fallback"):
                missing.append("model_id")
            if not any(not r.get("failed") for r in reports.get(d.id, [])):
                missing.append("analyst_report")
            if d.skill_versions is None:
                missing.append("skill_versions")
        if d.take and not d.block_reason and d.id not in risks and d.ai_reviewed:
            missing.append("risk_decision")
        if d.id in intents and (d.id not in risks or risks[d.id].action == "veto"):
            missing.append("approving_risk_decision")
        if d.id in closed and d.id not in outcomes:
            missing.append("outcome")
        if missing:
            incomplete.append((d.id, tuple(missing)))
    return ChainReport(len(decisions), len(decisions) - len(incomplete), incomplete)
