"""Print the PRD section 9 KPIs and the Phase 1 exit criteria for this installation.

    uv run python scripts/kpi_report.py [--since 2026-01-01] [--json]

Reads the database named by HNYZON_DATABASE_URL (default tenant) and changes nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.core.clock import SystemClock  # noqa: E402
from app.core.config import load_settings  # noqa: E402
from app.memory.analytics import AnalyticsService  # noqa: E402
from app.memory.kpi import KpiService  # noqa: E402
from app.platform.bootstrap import default_tenant_id  # noqa: E402
from app.platform.db.session import Database  # noqa: E402


def render(report: dict) -> str:  # type: ignore[type-arg]
    s, q, e, g = report["safety"], report["quality"], report["efficiency"], report["engagement"]
    lines = [
        f"# Hnyzon KPI report ({report['generated_at']})",
        "",
        "## Safety (targets are absolute)",
    ]
    out = s["orders_outside_limits"]
    lines.append(f"- orders outside limits: **{out['value']}** of {out['of']} (target 0)")
    ks = s["kill_switch"]
    lines.append(
        f"- kill switch: {ks['engagements']} engagement(s), {ks['sweeps']} sweep(s), success rate **{ks['success_rate_percent']}%** (target 100%)"
    )
    lines.append(f"- reconciliation mismatch alerts: {s['reconciliation']['mismatch_alerts']}")
    lines += ["", "## Quality (reported, no return target is promised)"]
    c = q["complete_reasoning_percent"]
    lines.append(
        f"- decisions with a complete reason chain: **{c['value']}%** of {c['decisions']} (target {c['target']:g}%)"
    )
    for cal in q["calibration"]:
        lines.append(
            f"- calibration {cal['strategy']}: {cal['status']}, ECE {cal['ece']}, {cal['samples']} closed trades"
        )
    lines.append(f"- AI vs rules-only baseline: {q['ai_vs_baseline']['summary']}")
    lines += ["", "## Efficiency"]
    lines.append(
        f"- LLM cost per judged trigger: {e['llm_cost_per_judged_trigger_usd']} USD (total {e['llm_total_usd']}, {e['unpriced_llm_calls']} unpriced call(s))"
    )
    lat = e["trigger_to_decision_seconds"]
    lines.append(
        f"- trigger to decision: p50 {lat['p50']} s, p95 {lat['p95']} s over {lat['samples']} decision(s) (budget p95 {lat['budget_p95']:g} s)"
    )
    lines += ["", "## Engagement"]
    lines.append(
        f"- strategies: {g['strategies']}; weeks of use: {g['weeks_of_use']}; weekly reviews: {g['weekly_reviews']}"
    )
    lines.append(
        f"- promotions to live that came from paper: {g['promotions_that_came_from_paper_percent']}% of {g['promotions_to_live']}"
    )
    lines += ["", "## Phase 1 exit criteria"]
    for crit in report["phase1_exit"]:
        mark = {True: "MET", False: "NOT MET", None: "CANNOT TELL"}[crit["met"]]
        lines.append(f"- [{mark}] {crit['label']} - {crit['detail']}")
    return "\n".join(lines)


async def main(since: datetime | None, as_json: bool) -> int:
    settings = load_settings()
    db = Database(settings.database_url)
    try:
        report = await KpiService(db, SystemClock(), AnalyticsService(db)).report(
            default_tenant_id(settings.default_tenant_name), since
        )
    finally:
        await db.dispose()
    print(json.dumps(report, indent=2, default=str) if as_json else render(report))
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--since", type=lambda v: datetime.fromisoformat(v).replace(tzinfo=UTC), default=None
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.since, args.json)))
