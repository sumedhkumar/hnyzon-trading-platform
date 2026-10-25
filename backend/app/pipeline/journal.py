"""Decision journal writer (FR-M8-01 foundation, PRD principle 3): EVERY trigger leaves a decision row with its reason chain -
taken, declined, blocked before the AI ran, or failed. Rows are append-only; ``trace`` is the ordered story of the run.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import update

from app.core.interfaces import Clock, IdGenerator
from app.core.models import AgentReport, RiskDecision, Verdict
from app.pipeline.baseline import BaselineSim
from app.platform import audit
from app.platform.db.models import (
    AgentReportRow,
    BaselineResultRow,
    DecisionRow,
    LlmUsage,
    RiskDecisionRow,
    TradeMemoryRow,
)
from app.platform.db.session import Database


@dataclass
class JournalEntry:
    tenant_id: uuid.UUID
    decision_id: uuid.UUID
    trigger_id: uuid.UUID
    strategy_id: uuid.UUID
    run_id: str
    verdict: Verdict | None = None
    trace: list[str] = field(default_factory=list)
    reports: list[AgentReport] = field(default_factory=list)
    risk: RiskDecision | None = None
    block_reason: str | None = None
    context_hash: str | None = None
    context_ref: str | None = None
    prompt_version: str | None = None
    model_id: str | None = None
    skill_versions: list[dict[str, str]] = field(default_factory=list)
    extra: dict[str, Any] = field(
        default_factory=dict
    )  # truncations, analyst statuses, cost line...
    instrument: str = ""
    timeframe: str = ""
    baseline: BaselineSim | None = None  # the rules-only counterfactual (FR-M5-04)
    features: dict[str, str] = field(default_factory=dict)  # enumerated situation tokens (FR-M8-03)
    memory: tuple[str, list[float]] | None = None  # (summary, embedding) stored for recall

    def note(self, message: str) -> None:
        self.trace.append(message)


class DecisionJournal:
    def __init__(self, db: Database, clock: Clock, ids: IdGenerator) -> None:
        self._db, self._clock, self._ids = db, clock, ids

    async def write(self, e: JournalEntry) -> uuid.UUID:
        now = self._clock.now()
        v = e.verdict
        payload = {
            "verdict": v.model_dump(mode="json") if v else None,
            "trace": e.trace, "run_id": e.run_id, **e.extra,
        }  # fmt: skip
        async with self._db.session(e.tenant_id) as s:
            s.add(
                DecisionRow(
                    id=e.decision_id,
                    tenant_id=e.tenant_id,
                    trigger_id=e.trigger_id,
                    strategy_id=e.strategy_id,
                    verdict=payload,
                    take=bool(v.take) if v else False,
                    confidence=v.confidence if v else None,
                    ai_reviewed=v.ai_reviewed if v else False,
                    block_reason=e.block_reason,
                    context_hash=e.context_hash,
                    context_ref=e.context_ref,
                    prompt_version=e.prompt_version,
                    model_id=e.model_id,
                    skill_versions=list(e.skill_versions),
                    created_at=now,
                )
            )
            await s.flush()
            for report in e.reports:
                s.add(
                    AgentReportRow(
                        id=self._ids.new_id(),
                        tenant_id=e.tenant_id,
                        decision_id=e.decision_id,
                        agent=report.agent[:32],
                        report=report.model_dump(mode="json"),
                        created_at=now,
                    )
                )
            r = e.risk
            if r is not None:
                s.add(
                    RiskDecisionRow(
                        id=self._ids.new_id(),
                        tenant_id=e.tenant_id,
                        decision_id=e.decision_id,
                        action=r.action.value,
                        size=r.size,
                        sl=r.sl,
                        tp=r.tp,
                        size_factor=r.size_factor,
                        reasons=[x.model_dump(mode="json") for x in r.reasons],
                        ruleset_version=r.ruleset_version,
                        requires_manual_confirm=r.requires_manual_confirm,
                        entry_price=r.entry_price,
                        risk_amount=r.risk_amount,
                        risk_pct_used=r.risk_pct_used,
                        calibration_status=r.calibration_status.value,
                        pause_strategy=r.pause_strategy,
                        created_at=now,
                    )
                )
            if e.memory is not None:
                s.add(
                    TradeMemoryRow(
                        id=self._ids.new_id(),
                        tenant_id=e.tenant_id,
                        decision_id=e.decision_id,
                        strategy_id=e.strategy_id,
                        instrument=e.instrument,
                        summary=e.memory[0],
                        embedding=e.memory[1],
                        created_at=now,
                    )  # fmt: skip
                )
            b = e.baseline
            if b is not None:
                s.add(
                    BaselineResultRow(
                        id=self._ids.new_id(),
                        tenant_id=e.tenant_id,
                        decision_id=e.decision_id,
                        would_take=b.would_take,
                        direction=b.direction.value if b.direction else None,
                        size=b.size,
                        sl=b.sl,
                        tp=b.tp,
                        strategy_id=e.strategy_id,
                        instrument=e.instrument,
                        timeframe=e.timeframe,
                        entry_price=b.entry_price,
                        risk_amount=b.risk_amount,
                        opened_at=now,
                        reasons=list(b.reasons),
                    )
                )
            # cost rows were written during the run without a decision to point at; attach them now (llm_usage is mutable)
            await s.execute(
                update(LlmUsage)
                .where(LlmUsage.run_id == e.run_id, LlmUsage.decision_id.is_(None))
                .values(decision_id=e.decision_id)
            )
        await audit.append(
            self._db,
            e.tenant_id,
            self._clock,
            self._ids,
            actor="system:pipeline",
            action="decision.recorded",
            target=str(e.decision_id),
            after={
                "take": bool(v.take) if v else False,
                "blocked": e.block_reason,
                "risk": r.action.value if (r := e.risk) else None,
            },
            correlation_id=e.run_id,
        )
        return e.decision_id
