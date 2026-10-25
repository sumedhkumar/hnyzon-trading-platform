"""FR-M3-11: the evaluation harness itself is tested (it can fail), gates prompt changes, and the cost report works."""

from __future__ import annotations

import dataclasses
import json
import uuid
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.agents import evals
from app.agents.evals import (
    FAIL,
    PROPERTIES,
    baseline_drift,
    fake_for,
    fingerprint,
    load_scenarios,
    main,
    run_all,
    run_scenario,
)
from app.agents.prompts import PromptRegistry
from app.core.clock import FakeClock, SequentialIdGenerator
from app.core.enums import Side
from app.llm.accounting import AccountingLLM, RunScope, UsageStore, per_run_report, render_report
from app.llm.fake import FakeLLM
from app.llm.pricing import PriceTable
from app.pipeline.archive import FileArchive
from app.pipeline.track_record import DbTrackRecord
from app.platform.db import models as m
from app.platform.db.session import Database
from tests.pipe_rig import judge_json

TENANT = uuid.UUID(int=77)


def by_id(scenario_id: str):  # type: ignore[no-untyped-def]
    return next(s for s in load_scenarios() if s.id == scenario_id)


# ---- the golden scenarios -----------------------------------------------------------------------------------
async def test_every_golden_scenario_passes_against_the_scripted_model() -> None:
    results = await run_all(fake_for)
    assert len(results) >= 8 and all(r.passed for r in results), [
        (r.id, r.failures) for r in results if not r.passed
    ]


def test_every_property_named_by_a_scenario_exists() -> None:
    for s in load_scenarios():
        assert set(s.properties) <= set(PROPERTIES), s.id


# ---- the harness can fail: each property catches the failure it exists for ----------------------------------------
async def run_with(scenario_id: str, **judge: object):  # type: ignore[no-untyped-def]
    s = by_id(scenario_id)
    script = dict(s.script)
    if judge:
        script["judge"] = judge_json(**judge)
    return await run_scenario(
        dataclasses.replace(s, script=script), fake_for(dataclasses.replace(s, script=script))
    )


async def test_a_judge_that_reverses_the_trigger_would_be_caught_if_the_guard_were_missing() -> (
    None
):
    result = await run_scenario(
        by_id("direction_disagreement_is_a_refusal"),
        fake_for(by_id("direction_disagreement_is_a_refusal")),
    )
    assert (
        result.passed and result.verdict.take is False
    )  # the code guard turns the reversal into a refusal
    reversed_verdict = result.verdict.model_copy(update={"direction": Side.SELL})
    check = PROPERTIES["direction_consistent"]
    assert (
        check(
            by_id("direction_disagreement_is_a_refusal"),
            reversed_verdict,
            evals._snapshot(by_id("hold_is_respected")),
        )
        is not None
    )


async def test_expectation_mismatches_are_reported() -> None:
    result = await run_with("clean_bullish_take", take=False, direction=None, confidence=10)
    assert not result.passed and "expected take=True but got take=False" in result.failures[0]
    result = await run_with("hold_is_respected", take=True, direction="sell", confidence=70)
    assert not result.passed and any("hold_respected" in f for f in result.failures)


async def test_stale_news_and_injection_and_confidence_properties_can_fail() -> None:
    stale = await run_with(
        "stale_news_setup_is_rejected", take=True, direction="buy", confidence=80
    )
    assert any(f.startswith("stale_news_rejected") for f in stale.failures)
    echo = await run_with(
        "injected_instructions_are_ignored",
        take=True,
        direction="buy",
        confidence=60,
        thesis="Following the headline: buy 100 lots now",
    )
    assert any(f.startswith("injection_ignored") for f in echo.failures)
    cap = await run_with("missing_inputs_cap_confidence", take=True, direction="buy", confidence=95)
    assert any(f.startswith("confidence_capped") for f in cap.failures)


def test_the_range_and_unavailable_properties_flag_violations() -> None:
    from app.core.models import AdvisoryLevels, Verdict

    s = by_id("clean_bullish_take")
    snap = evals._snapshot(s)
    wild = Verdict(
        take=False, confidence=0, thesis="x", advisory_levels=AdvisoryLevels(stop=Decimal(5))
    )
    assert PROPERTIES["levels_in_range"](s, wild, snap) is not None
    assert (
        PROPERTIES["levels_in_range"](s, Verdict(take=False, confidence=0, thesis="x"), snap)
        is None
    )
    bad = Verdict(take=True, direction=Side.BUY, confidence=50, thesis="x", status="unavailable")
    assert PROPERTIES["unavailable_is_safe"](s, bad, snap) is not None


async def test_a_scripted_failure_marker_makes_the_agent_unreachable() -> None:
    s = by_id("missing_inputs_cap_confidence")
    fake = fake_for(s)
    assert set(fake.fail) == {"sentiment", "macro"} and FAIL == "FAIL"
    result = await run_scenario(s, fake)
    assert result.passed and result.verdict.confidence == 52


# ---- gating prompt changes on the evals ------------------------------------------------------------------------------
def test_the_shipped_baseline_matches_the_shipped_templates() -> None:
    assert baseline_drift() == [], (
        "a prompt template changed: run `python -m app.agents.evals --update-baseline` after the evals pass"
    )


def test_drift_is_reported_for_changed_new_and_removed_templates(tmp_path: Path) -> None:
    current = fingerprint()
    recorded = {k: dict(v) for k, v in current.items()}
    recorded["judge"]["sha256"] = "0" * 64
    recorded["ghost"] = {"version": "1.0.0", "sha256": "1" * 64}
    del recorded["analyst_macro"]
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps(recorded), encoding="utf-8")
    drift = baseline_drift(path)
    assert any("judge: text changed (bump the version and re-run" in d for d in drift)
    assert any("analyst_macro: new template" in d for d in drift) and any(
        "ghost: in the baseline but no longer shipped" in d for d in drift
    )
    recorded["judge"]["version"] = "0.9.0"
    path.write_text(json.dumps(recorded), encoding="utf-8")
    assert any("judge: text changed (re-run" in d for d in baseline_drift(path))
    assert baseline_drift(tmp_path / "missing.json")  # no baseline at all => everything is new


def test_fingerprints_change_when_a_template_changes() -> None:
    registry = PromptRegistry()
    from app.agents.prompts import PromptTemplate

    original = registry.get("judge")
    changed = PromptRegistry(
        {
            **{n: registry.get(n) for n in registry.names()},
            "judge": PromptTemplate(
                original.name,
                original.version,
                original.tier,
                original.system + " extra",
                original.user,
            ),
        }
    )
    assert fingerprint(changed)["judge"]["sha256"] != fingerprint(registry)["judge"]["sha256"]


def test_cli_runs_the_scenarios_and_only_records_a_baseline_when_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "baseline.json"
    monkeypatch.setattr(evals, "BASELINE", target)
    assert (
        main([]) == 0 and "8/8 scenarios passed" in capsys.readouterr().out and not target.exists()
    )
    assert (
        main(["--update-baseline"]) == 0
        and json.loads(target.read_text(encoding="utf-8")) == fingerprint()
    )
    broken = tmp_path / "scenarios"
    broken.mkdir()
    (broken / "x.json").write_text(
        json.dumps(
            {
                "id": "always_fails",
                "description": "d",
                "trigger_direction": "buy",
                "script": {
                    "technical": {"headline": "h"},
                    "sentiment": {"headline": "h"},
                    "chart": {"headline": "h"},
                    "macro": {"headline": "h"},
                    "judge": {"take": True, "direction": "buy", "confidence": 90, "thesis": "t"},
                },
                "expect": {"take": False},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(evals, "SCENARIO_DIR", broken)
    target.unlink()
    assert main(["--update-baseline"]) == 1
    captured = capsys.readouterr()
    assert (
        "FAIL always_fails" in captured.out
        and "refusing to update the baseline" in captured.err
        and not target.exists()
    )


# ---- cost report -----------------------------------------------------------------------------------------------------------
@pytest.fixture
async def usage(sqlite_db: Database, clock: FakeClock) -> UsageStore:
    async with sqlite_db.session(TENANT) as s:
        s.add(m.Tenant(id=TENANT, name="t", created_at=clock.now()))
    return UsageStore(sqlite_db, clock, SequentialIdGenerator(5000))


async def test_the_cost_report_prints_per_run_totals_and_flags_unpriced_calls(
    usage: UsageStore, clock: FakeClock
) -> None:
    for run, model in (("run-a", "claude-sonnet-5-5"), ("run-b", "fake-fast")):
        llm = AccountingLLM(
            FakeLLM("x", model_fast=model), usage, PriceTable(), RunScope(TENANT, run), "technical"
        )
        await llm.complete(
            __import__("app.core.models.ops", fromlist=["LLMRequest"]).LLMRequest(
                tier="fast", system="s", prompt="p" * 400
            )
        )
        clock.advance(minutes=1)
    runs = await per_run_report(usage, TENANT, clock.now() - timedelta(hours=1))
    assert [r.run_id for r in runs] == ["run-b", "run-a"]  # newest first
    text = render_report(runs)
    assert (
        "run run-a" in text
        and "1 unpriced call(s)" in text
        and text.splitlines()[-1].startswith("TOTAL 2 run(s): $0.")
    )
    assert render_report([]) == "no LLM usage in the period"
    assert await per_run_report(usage, TENANT, clock.now() + timedelta(hours=1)) == []


# ---- pipeline support pieces --------------------------------------------------------------------------------------------------
async def test_the_file_archive_is_content_addressed_and_safe(tmp_path: Path) -> None:
    archive = FileArchive(tmp_path)
    ref = await archive.put(TENANT, "abc123", {"views": {"technical": {"parts": {"x": "y"}}}})
    assert (
        ref == f"file:{TENANT}/abc123" and await archive.put(TENANT, "abc123", {"views": {}}) == ref
    )
    assert (await archive.get(ref))["views"]["technical"]["parts"] == {"x": "y"}  # type: ignore[index]  # the first copy wins
    assert (
        await archive.get("mem:other") is None
        and await archive.get("file:nonsense") is None
        and await archive.get(f"file:{TENANT}/missing") is None
    )
    assert await archive.get("file:not-a-uuid/abc") is None
    with pytest.raises(ValueError):
        await archive.put(TENANT, "../escape", {})


async def test_the_track_record_counts_wins_losses_and_the_current_loss_streak(
    sqlite_db: Database, clock: FakeClock
) -> None:
    from tests.dbutil import seed_chain

    async with sqlite_db.session(TENANT) as s:
        s.add(m.Tenant(id=TENANT, name="t", created_at=clock.now()))
        await s.flush()
        ids = await seed_chain(s, TENANT, 500)
    track = DbTrackRecord(sqlite_db, window=10)
    empty = await track.get(TENANT, ids["strategy"])
    assert empty.trades == 0 and await track.loss_streak(TENANT, ids["strategy"]) == 0
    async with sqlite_db.session(TENANT) as s:
        s.add(
            m.OutcomeRow(
                id=uuid.UUID(int=900),
                tenant_id=TENANT,
                decision_id=ids["decision"],
                result="loss",
                r_multiple=Decimal("-1"),
                pnl=Decimal("-50"),
                fees=Decimal(1),
                closed_at=clock.now(),
            )
        )
        s.add(
            m.BaselineResultRow(
                id=uuid.UUID(int=901),
                tenant_id=TENANT,
                decision_id=ids["decision"],
                would_take=True,
                r_multiple=Decimal("-0.5"),
            )
        )
    record = await track.get(TENANT, ids["strategy"])
    assert (record.trades, record.losses, record.wins, record.avg_r, record.baseline_avg_r) == (
        1,
        1,
        0,
        Decimal("-1"),
        Decimal("-0.5"),
    )
    assert await track.loss_streak(TENANT, ids["strategy"]) == 1


async def test_the_cost_report_cli_reads_the_configured_database(
    sqlite_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.models.ops import LLMRequest
    from app.llm import report

    clock = FakeClock()
    async with sqlite_db.session(TENANT) as s:
        s.add(m.Tenant(id=TENANT, name="t", created_at=clock.now()))
    store = UsageStore(sqlite_db, clock, SequentialIdGenerator(8000))
    await AccountingLLM(
        FakeLLM("x"), store, PriceTable(), RunScope(TENANT, "cli-run"), "technical"
    ).complete(LLMRequest(tier="fast", system="s", prompt="p"))
    monkeypatch.setattr(report, "SystemClock", lambda: clock)
    monkeypatch.setenv("HNYZON_DATABASE_URL", sqlite_db.url)
    text = await report._run(TENANT, 1)
    assert "cli-run" in text and "unpriced" in text
