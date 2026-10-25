"""PRD section 9 KPIs and the Phase 1 exit criteria, computed from stored data - including catching a planted safety violation."""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

from app.platform.db import models as m
from app.platform.db.session import Database
from tests.safety.conftest import count
from tests.safety.test_degraded_modes import strategy_with
from tests.stack_rig import TENANT, make_rig

ROOT = Path(__file__).resolve().parents[2]


async def test_a_fresh_installation_reports_cleanly_and_cannot_claim_the_exit_criteria(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        report = await rig.get("/api/v1/analytics/kpis")
        assert (
            report["safety"]["orders_outside_limits"]["value"] == 0
            and report["safety"]["kill_switch"]["success_rate_percent"] == 100.0
        )
        met = {c["id"]: c["met"] for c in report["phase1_exit"]}
        assert (
            met["weeks"] is False and met["reasoning"] is None
        )  # no decisions yet: cannot tell, and not claimed
        assert (
            report["engagement"]["weekly_active_users"]["measurable"] is False
            and report["teaching"]["measurable"] is False
        )


async def test_decisions_orders_and_the_kill_switch_show_up_in_the_kpis(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        sid = await strategy_with(rig)
        await rig.fire(sid)
        decision = await rig.latest_decision()
        await rig.post(f"/api/v1/decisions/{decision['id']}/confirm", {}, expect=200)
        report = await rig.get("/api/v1/analytics/kpis")
        assert report["safety"]["orders_outside_limits"] == {
            "value": 0,
            "of": 1,
            "ids": [],
            "target": 0,
        }
        assert report["quality"]["complete_reasoning_percent"] == {
            "value": 100.0,
            "decisions": 1,
            "complete": 1,
            "target": 90.0,
        }
        assert report["efficiency"]["trigger_to_decision_seconds"]["samples"] == 1
        met = {c["id"]: c["met"] for c in report["phase1_exit"]}
        assert met["reasoning"] is True and met["incidents"] is True and met["weeks"] is False

        await rig.post(
            "/api/v1/kill-switch/engage", {"reason": "kpi drill", "confirm": "ENGAGE"}, expect=200
        )
        ks = (await rig.get("/api/v1/analytics/kpis"))["safety"]["kill_switch"]
        assert ks["engagements"] == 1 and ks["sweeps"] == 1 and ks["success_rate_percent"] == 100.0
        # a position the kill switch closed has no price to measure an outcome from: the journal says so rather than inventing one
        assert (await rig.get("/api/v1/analytics/kpis"))["quality"]["complete_reasoning_percent"][
            "value"
        ] == 0.0


async def test_an_order_that_never_passed_the_risk_engine_is_counted_as_a_safety_incident(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        sid = await strategy_with(rig)
        await rig.fire(sid)
        decision = await rig.latest_decision()
        await rig.post(f"/api/v1/decisions/{decision['id']}/confirm", {}, expect=200)
        # tamper as an operator with database access could: an intent bigger than the engine allowed
        async with rig.stack.db.session(TENANT) as s:
            (risk,) = (await s.execute(m.RiskDecisionRow.__table__.select())).all()
        assert risk is not None and await count(rig, m.OrderIntentRow) == 1
        async with sqlite_db.admin_session() as s:
            from sqlalchemy import text

            await s.execute(text("DROP TRIGGER IF EXISTS trg_risk_decision_no_update"))
            await s.execute(text("UPDATE risk_decision SET size = size / 2"))
        report = await rig.get("/api/v1/analytics/kpis")
        assert report["safety"]["orders_outside_limits"]["value"] == 1
        assert {c["id"]: c["met"] for c in report["phase1_exit"]}["incidents"] is False


async def test_the_report_script_renders_every_section(sqlite_db: Database, tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location("kpi_report", ROOT / "scripts" / "kpi_report.py")
    assert spec and spec.loader
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    async with make_rig(sqlite_db, tmp_path) as rig:
        sid = await strategy_with(rig)
        await rig.fire(sid)
        text = module.render(await rig.get("/api/v1/analytics/kpis"))
    for heading in (
        "## Safety",
        "## Quality",
        "## Efficiency",
        "## Engagement",
        "## Phase 1 exit criteria",
    ):
        assert heading in text
    assert (
        "orders outside limits: **0**" in text and uuid and "CANNOT TELL" in text
    ) or "MET" in text
