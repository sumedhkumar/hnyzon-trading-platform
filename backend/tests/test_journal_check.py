"""FR-M8-01: every way a reason chain can be incomplete is detected and named."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.memory.journal_check import check_chains
from app.platform.db import models as m
from app.platform.db.session import Database
from tests.memory_rig import STRATEGY, T0, TENANT, Seeder

D = Decimal


class Builder:
    def __init__(self, db: Database) -> None:
        self.db, self.n = db, 0

    def uid(self) -> uuid.UUID:
        self.n += 1
        return uuid.UUID(int=45_000 + self.n)

    async def decision(
        self, *, trace: object = ("t",), verdict: object = {"take": True}, block: str | None = None, ai: bool = True, take: bool = True,
        context_hash: str | None = "c" * 64, prompt: str | None = "judge@1", model: str | None = "m", fallback: bool = False, skills: list[Any] | None = None,
        report: dict[str, Any] | None = {"failed": False}, risk: str | None = "approve", intent: bool = False, closed: bool = False, outcome: bool = False,
    ) -> uuid.UUID:  # fmt: skip
        did, tid = self.uid(), self.uid()
        payload: dict[str, Any] = {"trace": list(trace) if trace else [], "verdict": verdict}  # type: ignore[call-overload]
        if fallback:
            payload["fallback"] = "skip"
        async with self.db.session(TENANT) as s:
            s.add(m.TriggerEventRow(id=tid, tenant_id=TENANT, strategy_id=STRATEGY, instrument="XAUUSD", timeframe="M15", source="webhook", mode="ai_filter", dedupe_key=f"j{tid.int}", received_at=T0))  # fmt: skip
            await s.flush()
            s.add(m.DecisionRow(id=did, tenant_id=TENANT, trigger_id=tid, strategy_id=STRATEGY, take=take, confidence=70, ai_reviewed=ai, verdict=payload, block_reason=block,
                                context_hash=context_hash, prompt_version=prompt, model_id=model, skill_versions=[] if skills is None else skills, created_at=T0))  # fmt: skip
            await s.flush()
            if report is not None:
                s.add(
                    m.AgentReportRow(
                        id=self.uid(),
                        tenant_id=TENANT,
                        decision_id=did,
                        agent="technical",
                        report=report,
                        created_at=T0,
                    )
                )
            if risk is not None:
                s.add(m.RiskDecisionRow(id=self.uid(), tenant_id=TENANT, decision_id=did, action=risk, size=D("0.1"), size_factor=D(1), ruleset_version="1", created_at=T0))  # fmt: skip
            if intent or closed or outcome:
                iid = self.uid()
                s.add(m.OrderIntentRow(id=iid, tenant_id=TENANT, strategy_id=STRATEGY, decision_id=did, idempotency_key=f"k{iid.int}", instrument="XAUUSD", venue="paper", environment="PAPER",
                                       side="buy", qty=D("0.1"), sl=D(1990), created_at=T0))  # fmt: skip
                await s.flush()
                if closed:
                    s.add(m.PositionRecord(id=self.uid(), tenant_id=TENANT, strategy_id=STRATEGY, decision_id=did, intent_id=iid, instrument="XAUUSD", venue="paper", environment="PAPER", side="buy",
                                           qty=D("0.1"), entry_price=D(2000), sl=D(1990), tp=D(2020), venue_position_id=f"P{iid.int}", tag="t", risk_amount=D(100), status="closed",
                                           opened_at=T0, closed_at=T0 + timedelta(hours=1), close_price=D(2020), close_reason="tp", updated_at=T0))  # fmt: skip
                if outcome:
                    s.add(
                        m.OutcomeRow(
                            id=self.uid(),
                            tenant_id=TENANT,
                            decision_id=did,
                            result="win",
                            r_multiple=D(2),
                            pnl=D(200),
                            fees=D(1),
                            closed_at=T0 + timedelta(hours=1),
                        )
                    )
        return did


@pytest.fixture
async def builder(sqlite_db: Database) -> Builder:
    await Seeder(sqlite_db).base()
    return Builder(sqlite_db)


async def test_a_fully_evidenced_decision_is_complete(
    builder: Builder, sqlite_db: Database
) -> None:
    await builder.decision(intent=True, closed=True, outcome=True)
    report = await check_chains(sqlite_db, TENANT)
    assert (report.total, report.complete, report.percent, report.incomplete) == (1, 1, 100.0, [])
    assert (
        await check_chains(sqlite_db, TENANT, T0 + timedelta(days=1))
    ).percent == 100.0  # no decisions in range


@pytest.mark.parametrize(
    ("kwargs", "missing"),
    [
        ({"trace": ()}, "trace"),
        ({"verdict": None}, "verdict_or_block_reason"),
        ({"prompt": None}, "prompt_version"),
        ({"model": None}, "model_id"),
        ({"report": None}, "analyst_report"),
        ({"report": {"failed": True}}, "analyst_report"),
        ({"risk": None}, "risk_decision"),
        ({"intent": True, "risk": "veto"}, "approving_risk_decision"),
        ({"intent": True, "risk": None}, "approving_risk_decision"),
        ({"closed": True, "intent": True}, "outcome"),
    ],
)
async def test_each_missing_piece_of_evidence_is_named(
    builder: Builder, sqlite_db: Database, kwargs: dict[str, Any], missing: str
) -> None:
    did = await builder.decision(**kwargs)
    report = await check_chains(sqlite_db, TENANT)
    assert (
        report.complete == 0
        and report.incomplete[0][0] == did
        and missing in report.incomplete[0][1]
    )


async def test_ai_reviewed_decisions_that_never_built_a_context_are_flagged(
    builder: Builder, sqlite_db: Database
) -> None:
    await builder.decision(context_hash=None, report=None, prompt=None, model=None)
    ((_, missing),) = (await check_chains(sqlite_db, TENANT)).incomplete
    assert (
        "context_hash" in missing and "prompt_version" not in missing
    )  # no context => the later stages never ran


async def test_fallbacks_and_blocked_signals_are_explained_by_their_trace_alone(
    builder: Builder, sqlite_db: Database
) -> None:
    await builder.decision(
        ai=False,
        take=False,
        context_hash="c" * 64,
        prompt=None,
        model=None,
        report=None,
        risk=None,
        fallback=True,
    )  # all analysts down
    await builder.decision(
        ai=False,
        take=False,
        context_hash=None,
        prompt=None,
        model=None,
        report=None,
        risk=None,
        verdict=None,
        block="market data unavailable",
    )
    await builder.decision(
        model=None, fallback=True
    )  # the judge fell back: no model id, but the fallback flag says why
    report = await check_chains(sqlite_db, TENANT)
    assert report.total == 3 and report.percent == 100.0, report.incomplete
