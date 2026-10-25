"""Module 6 wiring: every pipeline run leaves its trade summary, features and rules-only baseline; recall feeds the next run."""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import update

from app.core.clock import FakeClock
from app.memory.recall import TradeMemory
from app.platform.db import models as m
from app.platform.db.session import Database
from tests.pipe_rig import NOW, STRATEGY, TENANT, PipeRig, judge_json, script

D = Decimal


@pytest.fixture
async def rig(sqlite_db: Database, clock: FakeClock) -> PipeRig:
    clock.set(NOW)
    return await PipeRig(sqlite_db, clock).setup()


async def test_a_run_stores_features_a_trade_summary_and_the_rules_only_baseline(
    rig: PipeRig,
) -> None:
    event = await rig.event()
    await rig.pipeline.process(event, rig.ctx())
    d = await rig.decision(event.id)
    features = d.verdict["features"]
    assert (
        features["confidence"] == "70s"
        and features["skills"] == "rig-skill"
        and features["direction"] == "buy"
    )
    (memory,) = await rig.rows(m.TradeMemoryRow)
    assert memory.decision_id == d.id and memory.outcome is None and len(memory.embedding) == 128
    assert memory.summary.startswith("XAUUSD M15 buy |") and "confidence=70s" in memory.summary
    (baseline,) = await rig.rows(m.BaselineResultRow)
    assert (
        baseline.decision_id == d.id
        and baseline.would_take is True
        and baseline.resolved_at is None
    )
    assert (
        baseline.size
        and baseline.sl
        and baseline.tp
        and baseline.entry_price
        and baseline.risk_amount
        and baseline.instrument == "XAUUSD"
    )


async def test_a_signal_the_ai_declined_still_gets_a_baseline_so_skipped_trades_can_be_judged_later(
    rig: PipeRig,
) -> None:
    rig.llm._script = script(judge=judge_json(take=False, confidence=20))
    event = await rig.event()
    await rig.pipeline.process(event, rig.ctx())
    d = await rig.decision(event.id)
    assert d.take is False
    (baseline,) = await rig.rows(m.BaselineResultRow)
    assert (
        baseline.would_take is True and baseline.decision_id == d.id
    )  # what the rules alone would have done
    assert await rig.rows(m.RiskDecisionRow) == []  # while the AI path made no risk assessment


async def test_resolved_outcomes_are_recalled_into_the_next_run_and_open_ones_are_not(
    rig: PipeRig,
) -> None:
    rig.deps.memory = TradeMemory(rig.db)
    first = await rig.event()
    await rig.pipeline.process(first, rig.ctx())
    rig.llm.requests.clear()
    await rig.pipeline.process(await rig.event(), rig.ctx())
    assert all(
        "none recalled" in r.prompt for r in rig.llm.requests if r.agent == "judge"
    )  # first trade is still open
    first_decision = await rig.decision(first.id)
    async with rig.db.session(first.tenant_id) as s:
        await s.execute(
            update(m.TradeMemoryRow)
            .where(m.TradeMemoryRow.decision_id == first_decision.id)
            .values(outcome="win", r_multiple=D("2.0"))
        )
    rig.llm.requests.clear()
    await rig.pipeline.process(await rig.event(), rig.ctx())
    judge_prompts = [r.prompt for r in rig.llm.requests if r.agent == "judge"]
    assert judge_prompts and all(
        "top 1 by similarity" in p and "win" in p for p in judge_prompts
    ), judge_prompts[0][:400]


async def test_the_real_calibration_service_decides_whether_auto_mode_may_trade_unattended(
    rig: PipeRig,
) -> None:
    """FR-M6-09 wiring: stored calibration status -> risk inputs -> the auto gate. Unknown means not calibrated."""
    from app.core.clock import SequentialIdGenerator
    from app.memory.calibration import CalibrationService
    from app.pipeline.risk_inputs import RiskInputsAssembler

    service = CalibrationService(rig.db, rig.clock, SequentialIdGenerator(97_000))
    rig.deps.risk_inputs = RiskInputsAssembler(
        rig.db, rig.clock, rig.registry, rig.limits_repo, rig.ks, rig.equity, rig.track, service
    )
    await rig.set_config({"broker_key": "paper-1", "execution_mode": "auto"})
    first = await rig.pipeline.process(await rig.event(), rig.ctx())
    assert (
        first.status == "judged"
        and "manual confirmation" in (first.reason or "")
        and rig.broker.calls == []
    )
    async with rig.db.session(TENANT) as s:
        s.add(
            m.CalibrationSnapshotRow(
                id=rig.ids.new_id(),
                tenant_id=TENANT,
                strategy_id=STRATEGY,
                status="calibrated",
                samples=60,
                buckets=[],
                config={},
                computed_at=rig.clock.now(),
            )
        )
    second = await rig.pipeline.process(await rig.event(), rig.ctx())
    assert second.status == "executed", second.reason
