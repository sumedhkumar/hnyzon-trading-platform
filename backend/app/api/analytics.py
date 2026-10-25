"""Analytics API (FR-M8-04/05/07/08/09): metrics, calibration curve, rules-vs-AI A/B, equity curve, costs, journal health, export."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import select

from app.api.deps import tenant_id_dep
from app.backtest.costs import RATES_NOTE
from app.backtest.replay import LLM_BACKTEST_CAVEAT
from app.core.clock import SystemClock, UuidGenerator
from app.memory.analytics import AnalyticsService, export_rows, to_csv
from app.memory.calibration import CalibrationService
from app.memory.journal_check import check_chains
from app.memory.metrics import GROUPS
from app.platform.db.models import Strategy

router = APIRouter(prefix="/api/v1/analytics", tags=["analytics"])


def _services(request: Request) -> tuple[AnalyticsService, CalibrationService]:
    db = request.app.state.db
    return AnalyticsService(db), CalibrationService(db, SystemClock(), UuidGenerator())


async def _require_strategy(
    request: Request, tenant: uuid.UUID, strategy_id: uuid.UUID | None
) -> None:
    if strategy_id is None:
        return
    async with request.app.state.db.session(tenant) as s:
        if (
            await s.execute(select(Strategy.id).where(Strategy.id == strategy_id))
        ).scalar_one_or_none() is None:
            raise HTTPException(status_code=404, detail="unknown strategy")


def _num(value: object) -> str | None:
    return None if value is None else str(value)


@router.get("/caveats")
async def caveats() -> dict[str, str]:
    """Text the UI must show next to any backtest/replay result (FR-M9-08) and any net-of-cost figure (FR-M9-04)."""
    return {"llm_backtest": LLM_BACKTEST_CAVEAT, "costs": RATES_NOTE}


@router.get("/metrics")
async def metrics(
    request: Request, strategy_id: uuid.UUID | None = None, group: str | None = Query(default=None), since: datetime | None = None,
    tenant: uuid.UUID = Depends(tenant_id_dep),
) -> dict[str, Any]:  # fmt: skip
    if group is not None and group not in GROUPS:
        raise HTTPException(status_code=422, detail=f"group must be one of {sorted(GROUPS)}")
    await _require_strategy(request, tenant, strategy_id)
    analytics, _ = _services(request)
    result = await analytics.metrics(tenant, strategy_id, group=group, since=since)
    return {"group_by": group, "groups": {k: v.as_dict() for k, v in result.items()}}


@router.get("/ab")
async def ab(
    request: Request,
    strategy_id: uuid.UUID | None = None,
    since: datetime | None = None,
    tenant: uuid.UUID = Depends(tenant_id_dep),
) -> dict[str, Any]:
    await _require_strategy(request, tenant, strategy_id)
    analytics, _ = _services(request)
    report = await analytics.ab(tenant, strategy_id, since)
    return {
        "ai_filtered": report.ai.as_dict(), "rules_only": report.baseline.as_dict(),
        "skipped": {"n": report.skipped.n, "avoided_losers": report.skipped.avoided_losers, "missed_winners": report.skipped.missed_winners,
                    "net_r_saved": str(report.skipped.net_r_saved), "verdict": report.skipped.verdict()},
        "delta_expectancy_r": str(report.delta_expectancy_r) if report.delta_expectancy_r is not None else None, "summary": report.summary,
    }  # fmt: skip


@router.get("/calibration")
async def calibration(
    request: Request,
    strategy_id: uuid.UUID,
    recompute: bool = False,
    tenant: uuid.UUID = Depends(tenant_id_dep),
) -> dict[str, Any]:
    await _require_strategy(request, tenant, strategy_id)
    _, service = _services(request)
    if recompute:
        await service.recompute(tenant, strategy_id)
    row = await service.latest(tenant, strategy_id)
    if row is None:
        return {"status": "not_calibrated", "samples": 0, "reason": "never computed", "buckets": []}
    return {"status": row.status, "samples": row.samples, "ece": str(row.ece) if row.ece is not None else None,
            "brier": str(row.brier) if row.brier is not None else None, "buckets": row.buckets, "reason": row.config.get("reason"),
            "computed_at": row.computed_at.isoformat()}  # fmt: skip


@router.get("/equity")
async def equity(
    request: Request, strategy_id: uuid.UUID, tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    await _require_strategy(request, tenant, strategy_id)
    analytics, _ = _services(request)
    points = await analytics.equity_curve(tenant, strategy_id)
    return {
        "points": [
            {"t": t.isoformat(), "cumulative_r": str(r), "cumulative_pnl": str(p)}
            for t, r, p in points
        ]
    }


@router.get("/costs")
async def costs(
    request: Request,
    strategy_id: uuid.UUID | None = None,
    since: datetime | None = None,
    tenant: uuid.UUID = Depends(tenant_id_dep),
) -> dict[str, Any]:
    await _require_strategy(request, tenant, strategy_id)
    analytics, _ = _services(request)
    c = await analytics.costs(tenant, since, strategy_id)
    return {
        "total_usd": str(c.total_usd), "unpriced_calls": c.unpriced_calls, "decisions": c.decisions, "executed_trades": c.executed_trades,
        "per_signal_usd": _num(c.per_signal_usd), "per_executed_trade_usd": _num(c.per_executed_trade_usd), "per_r_earned_usd": _num(c.per_r_earned_usd),
        "total_r": str(c.total_r),
    }  # fmt: skip


@router.get("/journal-health")
async def journal_health(
    request: Request, since: datetime | None = None, tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    report = await check_chains(request.app.state.db, tenant, since)
    return {"total": report.total, "complete": report.complete, "percent": report.percent,
            "incomplete": [{"decision_id": str(d), "missing": list(m)} for d, m in report.incomplete[:50]]}  # fmt: skip


@router.get("/kpis")
async def kpis(
    request: Request, since: datetime | None = None, tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    """The PRD section 9 KPIs and the Phase 1 exit criteria, from stored data (scripts/kpi_report.py prints the same)."""
    stack = request.app.state.stack
    if stack is None:
        raise HTTPException(status_code=503, detail="the application stack is not configured")
    report: dict[str, Any] = await stack.kpi.report(tenant, since)
    return report


@router.get("/export.csv", response_class=PlainTextResponse)
async def export_csv(
    request: Request, since: datetime | None = None, tenant: uuid.UUID = Depends(tenant_id_dep)
) -> PlainTextResponse:
    rows = await export_rows(request.app.state.db, tenant, since)
    return PlainTextResponse(
        to_csv(rows),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="journal.csv"'},
    )
