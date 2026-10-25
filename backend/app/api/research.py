"""Weekly reviews and backtests (FR-M8-06, FR-M9-01/08).

The caveat text is part of every backtest response so the UI cannot show a result without it.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import Field
from sqlalchemy import select

from app.api.common import Body, actor_dep, clean, not_found, stack_dep, stamp
from app.api.deps import tenant_id_dep
from app.backtest.costs import RATES_NOTE
from app.backtest.replay import LLM_BACKTEST_CAVEAT
from app.backtest.service import BacktestError, BacktestParams, BacktestService
from app.composition import Stack
from app.platform import audit
from app.platform.db.models import BacktestRunRow, Strategy, WeeklyReviewRow

router = APIRouter(prefix="/api/v1", tags=["research"])


def _service(stack: Stack) -> BacktestService:
    if stack.backtests is None:  # one service per stack so running replays are tracked
        stack.backtests = BacktestService(stack)
    service: BacktestService = stack.backtests
    return service


# ---- weekly reviews ---------------------------------------------------------------------------------------------------------------
@router.get("/reviews")
async def list_reviews(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    async with stack.db.session(tenant) as s:
        rows = list(
            (
                await s.execute(
                    select(WeeklyReviewRow).order_by(WeeklyReviewRow.week_start.desc()).limit(52)
                )
            ).scalars()
        )
        names = {x.id: x.name for x in (await s.execute(select(Strategy))).scalars()}
    return {
        "items": [
            {
                "id": str(r.id),
                "strategy_id": str(r.strategy_id),
                "strategy": names.get(r.strategy_id),
                "week_start": stamp(r.week_start),
                "proposal_id": str(r.proposal_id) if r.proposal_id else None,
                "report": clean(r.report),
            }
            for r in rows
        ]
    }


class ReviewBody(Body):
    strategy_id: uuid.UUID
    week_start: datetime | None = None
    force: bool = False


@router.post("/reviews/run")
async def run_review(
    body: ReviewBody,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    async with stack.db.session(tenant) as s:
        if (
            await s.execute(select(Strategy.id).where(Strategy.id == body.strategy_id))
        ).scalar_one_or_none() is None:
            raise not_found("strategy")
    report = await stack.review.run(tenant, body.strategy_id, body.week_start, force=body.force)
    await audit.append(
        stack.db,
        tenant,
        stack.clock,
        stack.ids,
        actor=actor,
        action="review.run",
        target=str(body.strategy_id),
        after={"week": report.week_start.isoformat(), "forced": body.force},
    )
    return clean(report.as_dict())  # type: ignore[no-any-return]


# ---- backtests --------------------------------------------------------------------------------------------------------------------
class BacktestBody(Body):
    strategy_id: uuid.UUID
    params: BacktestParams = Field(...)


@router.get("/backtests/caveats")
async def backtest_caveats() -> dict[str, str]:
    return {"llm_backtest": LLM_BACKTEST_CAVEAT, "costs": RATES_NOTE}


@router.post("/backtests", status_code=202)
async def start_backtest(
    body: BacktestBody,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    try:
        run_id = await _service(stack).start(tenant, body.strategy_id, body.params)
    except BacktestError as exc:
        raise HTTPException(status_code=422, detail=exc.message) from None
    await audit.append(
        stack.db,
        tenant,
        stack.clock,
        stack.ids,
        actor=actor,
        action="backtest.start",
        target=str(run_id),
        after={"strategy": str(body.strategy_id)},
    )
    return {"id": str(run_id), "status": "running", "caveat": LLM_BACKTEST_CAVEAT}


def _run_json(r: BacktestRunRow, *, full: bool) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": str(r.id),
        "strategy_id": str(r.strategy_id),
        "status": r.status,
        "params": clean(r.params),
        "error": r.error,
        "created_at": stamp(r.created_at),
        "finished_at": stamp(r.finished_at),
        "caveat": LLM_BACKTEST_CAVEAT,
    }
    report = clean(r.report) if r.report else None
    if report is not None and not full:
        report = {
            k: report[k]
            for k in (
                "bars",
                "triggers",
                "decisions",
                "executed",
                "cached_decisions",
                "fingerprint",
                "metrics",
                "ab",
            )
            if k in report
        }
    out["report"] = report
    return out


@router.get("/backtests")
async def list_backtests(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    async with stack.db.session(tenant) as s:
        rows = list(
            (
                await s.execute(
                    select(BacktestRunRow).order_by(BacktestRunRow.created_at.desc()).limit(50)
                )
            ).scalars()
        )
    return {"items": [_run_json(r, full=False) for r in rows], "caveat": LLM_BACKTEST_CAVEAT}


@router.get("/backtests/{run_id}")
async def get_backtest(
    run_id: uuid.UUID, stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    async with stack.db.session(tenant) as s:
        row = (
            await s.execute(select(BacktestRunRow).where(BacktestRunRow.id == run_id))
        ).scalar_one_or_none()
    if row is None:
        raise not_found("backtest")
    return _run_json(row, full=True)
