"""Decisions API (FR-M10-01/02/08): reason chain, provenance, confidence + calibration, replay stages, explicit execute.

Every decision is explained by what was stored when it was made - nothing here asks a model anything. ``execute`` is computed
server-side so the UI can never offer a button the executor would refuse, and every disabled state carries its reason.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import Field
from sqlalchemy import select

from app.api.common import Body, actor_dep, clean, money, not_found, stack_dep, stamp
from app.api.deps import tenant_id_dep
from app.composition import Stack
from app.core.enums import RiskAction, Side, StrategyState, TriggerMode
from app.core.models import RiskDecision
from app.execution.executor import ExecutionRequest
from app.platform import audit
from app.platform.db.models import (
    AgentReportRow,
    BaselineResultRow,
    DecisionActionRow,
    DecisionRow,
    OrderIntentRow,
    OutcomeRow,
    PositionRecord,
    RiskDecisionRow,
    Strategy,
    TriggerEventRow,
)
from app.risk.killswitch import KillSwitchState

router = APIRouter(prefix="/api/v1/decisions", tags=["decisions"])
CONFIRM_TTL = timedelta(minutes=30)
STAGES = ("trigger", "data", "context", "analysts", "judge", "risk", "execution", "outcome")


def risk_from_row(row: RiskDecisionRow) -> RiskDecision:
    """Rebuild the stored risk decision exactly (all execution fields were persisted, so nothing is re-derived)."""
    from app.core.enums import CalibrationStatus
    from app.core.models.trading import RiskReason

    return RiskDecision(
        action=RiskAction(row.action), size=row.size, sl=row.sl, tp=row.tp, size_factor=row.size_factor,
        reasons=tuple(RiskReason.model_validate(r) for r in (row.reasons or [])), ruleset_version=row.ruleset_version,
        requires_manual_confirm=row.requires_manual_confirm, calibration_status=CalibrationStatus(row.calibration_status or "not_calibrated"),
        entry_price=row.entry_price, risk_amount=row.risk_amount, risk_pct_used=row.risk_pct_used, pause_strategy=row.pause_strategy,
    )  # fmt: skip


def status_of(
    d: DecisionRow,
    risk: RiskDecisionRow | None,
    intent: bool,
    action: DecisionActionRow | None,
    mode: str,
) -> tuple[str, str]:
    payload = d.verdict or {}
    verdict = payload.get("verdict") or {}
    if action is not None and action.action == "rejected":
        return "rejected", "Rejected by you"
    if intent:
        return "executed", "Order placed"
    if d.block_reason:
        return "blocked", "Blocked before a verdict"
    if verdict.get("status") == "unavailable":
        return (
            ("ai_unavailable", "AI unavailable - rules signal forwarded")
            if d.take
            else ("ai_unavailable", "AI unavailable - skipped")
        )
    if not d.take:
        return "declined", "AI declined the signal"
    if risk is None:
        return "no_risk", "No risk assessment"
    if risk.action == RiskAction.VETO.value:
        return "vetoed", "Vetoed by the risk engine"
    if mode in ("shadow", "observe"):
        return "shadow", "Shadow mode: recorded, never executed"
    if risk.requires_manual_confirm:
        return "awaiting_confirmation", "Waiting for your confirmation"
    return "approved", "Approved by risk (not executed)"


def summary_row(
    d: DecisionRow,
    trigger: TriggerEventRow | None,
    strategy: Strategy | None,
    risk: RiskDecisionRow | None,
    intent: bool,
    action: DecisionActionRow | None,
) -> dict[str, Any]:
    payload = d.verdict or {}
    verdict = payload.get("verdict") or {}
    mode = (trigger.mode_override or trigger.mode) if trigger else "ai_filter"
    code, label = status_of(d, risk, intent, action, mode)
    return {
        "id": str(d.id), "created_at": stamp(d.created_at), "status": code, "status_label": label,
        "instrument": trigger.instrument if trigger else None, "timeframe": trigger.timeframe if trigger else None,
        "strategy_id": str(d.strategy_id), "strategy": strategy.name if strategy else None, "direction": verdict.get("direction") or (trigger.direction if trigger else None),
        "take": d.take, "confidence": d.confidence, "ai_reviewed": d.ai_reviewed, "block_reason": d.block_reason, "mode": mode,
        "risk_action": risk.action if risk else None, "size": money(risk.size) if risk else None,
        "cached_judgment": "cached_judgment" in payload, "headline": (verdict.get("thesis") or d.block_reason or "")[:240],
    }  # fmt: skip


async def execute_state(
    stack: Stack,
    tenant: uuid.UUID,
    d: DecisionRow,
    risk: RiskDecisionRow | None,
    strategy: Strategy | None,
    status: str,
) -> dict[str, Any]:
    """Can this decision be executed right now? If not, every reason (FR-M10-02)."""
    reasons: list[str] = []
    labels = {
        "executed": "an order was already placed for this decision", "rejected": "you rejected this decision",
        "declined": "the AI declined this signal", "blocked": "the signal was blocked before a verdict", "ai_unavailable": "the AI was unavailable, so there is nothing to confirm",
        "no_risk": "the risk engine did not assess this signal", "shadow": "shadow mode records decisions and never trades",
    }  # fmt: skip
    if status in labels:
        reasons.append(labels[status])
    if status == "vetoed" and risk is not None:
        veto = [r.get("detail", "") for r in (risk.reasons or []) if r.get("outcome") == "veto"][:2]
        reasons.append("the risk engine vetoed it" + (": " + "; ".join(veto) if veto else ""))
    ks: KillSwitchState = await stack.kill_switch.effective(tenant, d.strategy_id)
    if ks.engaged:
        reasons.append(f"the kill switch is engaged ({ks.reason or 'no reason given'})")
    if strategy is None:
        reasons.append("the strategy no longer exists")
    else:
        if strategy.state not in (StrategyState.PAPER.value, StrategyState.LIVE.value):
            reasons.append(f"the strategy is {strategy.state}")
        key = (strategy.config or {}).get("broker_key")
        if not key:
            reasons.append("no broker is linked to this strategy")
        else:
            try:
                handle = stack.brokers.get(str(key))
                health = await handle.broker.healthcheck()
                if not health.ok:
                    reasons.append(f"the venue is not ready ({health.detail or 'unhealthy'})")
            except Exception as exc:
                reasons.append(f"the broker is not available ({type(exc).__name__})")
    if status == "awaiting_confirmation" and stack.clock.now() - d.created_at > CONFIRM_TTL:
        reasons.append(
            f"the signal is older than {int(CONFIRM_TTL.total_seconds() // 60)} minutes: run the analysis again"
        )
    return {"can_execute": status == "awaiting_confirmation" and not reasons, "reasons": reasons}


async def _load(stack: Stack, tenant: uuid.UUID, decision_id: uuid.UUID) -> dict[str, Any]:
    async with stack.db.session(tenant) as s:
        d = (
            await s.execute(select(DecisionRow).where(DecisionRow.id == decision_id))
        ).scalar_one_or_none()
        if d is None:
            raise not_found("decision")
        trigger = (
            await s.execute(select(TriggerEventRow).where(TriggerEventRow.id == d.trigger_id))
        ).scalar_one_or_none()
        strategy = (
            await s.execute(select(Strategy).where(Strategy.id == d.strategy_id))
        ).scalar_one_or_none()
        risk = (
            await s.execute(select(RiskDecisionRow).where(RiskDecisionRow.decision_id == d.id))
        ).scalar_one_or_none()
        reports = list(
            (
                await s.execute(
                    select(AgentReportRow)
                    .where(AgentReportRow.decision_id == d.id)
                    .order_by(AgentReportRow.created_at)
                )
            ).scalars()
        )
        intent = (
            await s.execute(select(OrderIntentRow).where(OrderIntentRow.decision_id == d.id))
        ).scalar_one_or_none()
        position = (
            await s.execute(select(PositionRecord).where(PositionRecord.decision_id == d.id))
        ).scalar_one_or_none()
        outcome = (
            await s.execute(select(OutcomeRow).where(OutcomeRow.decision_id == d.id))
        ).scalar_one_or_none()
        baseline = (
            await s.execute(select(BaselineResultRow).where(BaselineResultRow.decision_id == d.id))
        ).scalar_one_or_none()
        action = (
            await s.execute(select(DecisionActionRow).where(DecisionActionRow.decision_id == d.id))
        ).scalar_one_or_none()
    return {
        "d": d,
        "trigger": trigger,
        "strategy": strategy,
        "risk": risk,
        "reports": reports,
        "intent": intent,
        "position": position,
        "outcome": outcome,
        "baseline": baseline,
        "action": action,
    }


def reason_chain(trace: list[str]) -> list[dict[str, str]]:
    """Group the stored trace lines by their stage prefix (``data:``, ``risk:`` ...), keeping their order."""
    out: list[dict[str, str]] = []
    for line in trace:
        stage, sep, rest = line.partition(":")
        out.append(
            {
                "stage": stage.strip().lower() if sep and len(stage) < 24 else "note",
                "text": (rest if sep and len(stage) < 24 else line).strip(),
            }
        )
    return out


def risk_json(risk: RiskDecisionRow | None) -> dict[str, Any] | None:
    if risk is None:
        return None
    return {
        "action": risk.action, "size": money(risk.size), "sl": money(risk.sl), "tp": money(risk.tp), "size_factor": money(risk.size_factor),
        "entry_price": money(risk.entry_price), "risk_amount": money(risk.risk_amount), "risk_pct_used": money(risk.risk_pct_used),
        "requires_manual_confirm": risk.requires_manual_confirm, "calibration_status": risk.calibration_status, "ruleset_version": risk.ruleset_version,
        "reasons": clean(risk.reasons or []), "pause_strategy": risk.pause_strategy,
    }  # fmt: skip


@router.get("")
async def list_decisions(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep), strategy_id: uuid.UUID | None = None, status: str | None = None,
    since: datetime | None = None, before: datetime | None = None, limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:  # fmt: skip
    async with stack.db.session(tenant) as s:
        q = (
            select(DecisionRow)
            .order_by(DecisionRow.created_at.desc())
            .limit(limit * 3 if status else limit)
        )
        if strategy_id:
            q = q.where(DecisionRow.strategy_id == strategy_id)
        if since:
            q = q.where(DecisionRow.created_at >= since)
        if before:
            q = q.where(DecisionRow.created_at < before)
        rows = list((await s.execute(q)).scalars())
        ids = [d.id for d in rows]
        triggers = (
            {
                t.id: t
                for t in (
                    await s.execute(
                        select(TriggerEventRow).where(
                            TriggerEventRow.id.in_([d.trigger_id for d in rows])
                        )
                    )
                ).scalars()
            }
            if rows
            else {}
        )
        strategies = {x.id: x for x in (await s.execute(select(Strategy))).scalars()}
        risks = (
            {
                r.decision_id: r
                for r in (
                    await s.execute(
                        select(RiskDecisionRow).where(RiskDecisionRow.decision_id.in_(ids))
                    )
                ).scalars()
            }
            if ids
            else {}
        )
        intents = (
            {
                i.decision_id
                for i in (
                    await s.execute(
                        select(OrderIntentRow).where(OrderIntentRow.decision_id.in_(ids))
                    )
                ).scalars()
            }
            if ids
            else set()
        )
        actions = (
            {
                a.decision_id: a
                for a in (
                    await s.execute(
                        select(DecisionActionRow).where(DecisionActionRow.decision_id.in_(ids))
                    )
                ).scalars()
            }
            if ids
            else {}
        )
    items = [
        summary_row(
            d,
            triggers.get(d.trigger_id),
            strategies.get(d.strategy_id),
            risks.get(d.id),
            d.id in intents,
            actions.get(d.id),
        )
        for d in rows
    ]
    if status:
        items = [i for i in items if i["status"] == status]
    items = items[:limit]
    return {"items": items, "next_before": items[-1]["created_at"] if len(items) == limit else None}


@router.get("/{decision_id}")
async def decision_detail(
    decision_id: uuid.UUID,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
) -> dict[str, Any]:
    x = await _load(stack, tenant, decision_id)
    d: DecisionRow = x["d"]
    risk: RiskDecisionRow | None = x["risk"]
    payload = d.verdict or {}
    verdict = payload.get("verdict") or {}
    base = summary_row(d, x["trigger"], x["strategy"], risk, x["intent"] is not None, x["action"])
    execute = await execute_state(stack, tenant, d, risk, x["strategy"], base["status"])
    calibration = (await stack.calibration.latest(tenant, d.strategy_id)) if x["strategy"] else None
    position: PositionRecord | None = x["position"]
    outcome: OutcomeRow | None = x["outcome"]
    baseline: BaselineResultRow | None = x["baseline"]
    return {
        **base,
        "trigger": None if x["trigger"] is None else {
            "id": str(x["trigger"].id), "source": x["trigger"].source, "mode": x["trigger"].mode, "effective_mode": x["trigger"].mode_override or x["trigger"].mode,
            "direction": x["trigger"].direction, "bar_time": stamp(x["trigger"].bar_time), "received_at": stamp(x["trigger"].received_at)},
        "verdict": clean(verdict), "reason_chain": reason_chain(list(payload.get("trace") or [])),
        "confidence": {"value": d.confidence, "calibration_status": calibration.status if calibration else "not_calibrated", "ece": money(calibration.ece) if calibration else None,
                       "samples": calibration.samples if calibration else 0,
                       "note": "Stated confidence is not a probability until the strategy is calibrated." if not calibration or calibration.status != "calibrated" else "Calibrated against realised win rates."},
        "analysts": [{"agent": r.agent, **clean(r.report)} for r in x["reports"]],
        "risk": risk_json(risk), "features": clean(payload.get("features") or {}), "skills": clean(d.skill_versions or []),
        "prompt_version": d.prompt_version, "model_id": d.model_id, "context_hash": d.context_hash, "cost": clean(payload.get("cost")),
        "fallback": payload.get("fallback"), "truncations": clean(payload.get("truncations") or []), "cached": clean(payload.get("cached_judgment")),
        "execution": None if x["intent"] is None else {
            "intent_id": str(x["intent"].id), "venue": x["intent"].venue, "environment": x["intent"].environment, "side": x["intent"].side, "qty": money(x["intent"].qty),
            "sl": money(x["intent"].sl), "tp": money(x["intent"].tp),
            "position": None if position is None else {
                "id": str(position.id), "status": position.status, "entry_price": money(position.entry_price), "close_price": money(position.close_price),
                "close_reason": position.close_reason, "opened_at": stamp(position.opened_at), "closed_at": stamp(position.closed_at), "tag": position.tag}},
        "outcome": None if outcome is None else {"result": outcome.result, "r_multiple": money(outcome.r_multiple), "pnl": money(outcome.pnl), "fees": money(outcome.fees), "closed_at": stamp(outcome.closed_at)},
        "baseline": None if baseline is None else {"would_take": baseline.would_take, "r_multiple": money(baseline.r_multiple), "result": baseline.result, "exit_reason": baseline.exit_reason},
        "action": None if x["action"] is None else {"action": x["action"].action, "actor": x["action"].actor, "at": stamp(x["action"].created_at)},
        "execute": execute,
    }  # fmt: skip


@router.get("/{decision_id}/replay")
async def decision_replay(
    decision_id: uuid.UUID,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
) -> dict[str, Any]:
    """The replay drawer (FR-M10-08): each stage with the data it saw and what it produced, in order."""
    x = await _load(stack, tenant, decision_id)
    d: DecisionRow = x["d"]
    payload = d.verdict or {}
    chain = reason_chain(list(payload.get("trace") or []))
    by_stage: dict[str, list[str]] = {}
    for item in chain:
        by_stage.setdefault(item["stage"], []).append(item["text"])
    archived = await stack.archive.get(d.context_ref) if d.context_ref else None
    raw_views = archived.get("views") if isinstance(archived, dict) else None
    views: dict[str, Any] = raw_views if isinstance(raw_views, dict) else {}
    risk = x["risk"]
    stages: list[dict[str, Any]] = [
        {"stage": "trigger", "title": "Trigger", "saw": clean({"source": x["trigger"].source, "mode": x["trigger"].mode_override or x["trigger"].mode, "bar_time": stamp(x["trigger"].bar_time)}) if x["trigger"] else {},
         "produced": [f"{x['trigger'].direction or 'setup'} signal on {x['trigger'].instrument} {x['trigger'].timeframe}"] if x["trigger"] else []},
        {"stage": "data", "title": "Verified data", "saw": {"features": clean(payload.get("features") or {})}, "produced": by_stage.get("data", [])},
        {"stage": "context", "title": "Context pack", "saw": {"context_hash": d.context_hash, "truncations": clean(payload.get("truncations") or [])}, "produced": by_stage.get("context", [])},
        {"stage": "analysts", "title": "Analysts", "saw": {a: clean(v) for a, v in views.items()} or {"note": "context archive not available for this decision"},
         "produced": [f"{r.agent}: {'FAILED - ' + str(r.report.get('error')) if r.report.get('failed') else r.report.get('headline', '')}" for r in x["reports"]]},
        {"stage": "judge", "title": "Judge", "saw": {"prompt_version": d.prompt_version, "model": d.model_id, "skills": clean(d.skill_versions or [])}, "produced": by_stage.get("judge", []) or [(payload.get("verdict") or {}).get("thesis", "")]},
        {"stage": "risk", "title": "Risk engine (no AI)", "saw": {"rules": risk.ruleset_version if risk else None}, "produced": [f"{r.get('rule')}: {r.get('outcome')} - {r.get('detail')}" for r in (risk.reasons if risk else [])] or by_stage.get("risk", [])},
        {"stage": "execution", "title": "Executor", "saw": {"intent": bool(x["intent"])}, "produced": by_stage.get("execution", []) + ([f"order placed on {x['intent'].venue} ({x['intent'].environment})"] if x["intent"] else [])},
        {"stage": "outcome", "title": "Outcome", "saw": {}, "produced": [f"{x['outcome'].result} {x['outcome'].r_multiple} R"] if x["outcome"] else ["still open or never executed"]},
    ]  # fmt: skip
    return {"decision_id": str(d.id), "stages": stages, "order": list(STAGES)}


class ConfirmBody(Body):
    note: str = Field(default="", max_length=300)


@router.post("/{decision_id}/confirm")
async def confirm_decision(
    decision_id: uuid.UUID, body: ConfirmBody, stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep), actor: str = Depends(actor_dep)
) -> dict[str, Any]:  # fmt: skip
    return await confirm(stack, tenant, decision_id, actor)


async def confirm(
    stack: Stack, tenant: uuid.UUID, decision_id: uuid.UUID, actor: str
) -> dict[str, Any]:
    """Execute a decision a person approved. Shared by the button and the signed notification link."""
    x = await _load(stack, tenant, decision_id)
    d: DecisionRow = x["d"]
    risk: RiskDecisionRow | None = x["risk"]
    status, _ = status_of(
        d,
        risk,
        x["intent"] is not None,
        x["action"],
        (x["trigger"].mode_override or x["trigger"].mode) if x["trigger"] else "ai_filter",
    )
    state = await execute_state(stack, tenant, d, risk, x["strategy"], status)
    if not state["can_execute"] or risk is None or x["strategy"] is None:
        raise HTTPException(
            status_code=409,
            detail="; ".join(state["reasons"]) or "this decision cannot be executed",
        )
    verdict = (d.verdict or {}).get("verdict") or {}
    side = Side(verdict["direction"])
    request = ExecutionRequest(
        tenant_id=tenant, strategy_id=d.strategy_id, decision_id=d.id, broker_key=str((x["strategy"].config or {}).get("broker_key")), instrument=x["trigger"].instrument,
        side=side, mode=TriggerMode(x["trigger"].mode_override or x["trigger"].mode), risk=risk_from_row(risk),
        live_authorized=x["strategy"].state == StrategyState.LIVE.value, confirmed_by=actor,
    )  # fmt: skip
    result = await stack.executor.execute(request)
    await audit.append(
        stack.db,
        tenant,
        stack.clock,
        stack.ids,
        actor=actor,
        action="decision.confirm",
        target=str(d.id),
        after={"status": result.status, "message": result.message},
    )
    stack.hub.publish(
        tenant,
        "order",
        {"decision_id": str(d.id), "status": result.status, "message": result.message},
    )
    if result.status != "executed":
        raise HTTPException(
            status_code=409,
            detail=f"{result.status}: {result.message}"
            + (f" ({'; '.join(result.reasons)})" if result.reasons else ""),
        )
    async with stack.db.session(tenant) as s:
        s.add(
            DecisionActionRow(
                id=stack.ids.new_id(),
                tenant_id=tenant,
                decision_id=d.id,
                action="approved",
                actor=actor,
                detail=result.message[:300],
                created_at=stack.clock.now(),
            )
        )
    return {
        "status": "executed",
        "message": result.message,
        "intent_id": str(result.intent_id) if result.intent_id else None,
    }


class RejectBody(Body):
    reason: str = Field(default="", max_length=300)


@router.post("/{decision_id}/reject")
async def reject_decision(
    decision_id: uuid.UUID, body: RejectBody, stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep), actor: str = Depends(actor_dep)
) -> dict[str, Any]:  # fmt: skip
    return await reject(stack, tenant, decision_id, actor, body.reason)


async def reject(
    stack: Stack, tenant: uuid.UUID, decision_id: uuid.UUID, actor: str, reason: str = ""
) -> dict[str, Any]:
    x = await _load(stack, tenant, decision_id)
    if x["action"] is not None:
        raise HTTPException(
            status_code=409, detail=f"already {x['action'].action} by {x['action'].actor}"
        )
    if x["intent"] is not None:
        raise HTTPException(status_code=409, detail="an order was already placed for this decision")
    async with stack.db.session(tenant) as s:
        s.add(
            DecisionActionRow(
                id=stack.ids.new_id(),
                tenant_id=tenant,
                decision_id=decision_id,
                action="rejected",
                actor=actor,
                detail=reason[:300] or None,
                created_at=stack.clock.now(),
            )
        )
    await audit.append(
        stack.db,
        tenant,
        stack.clock,
        stack.ids,
        actor=actor,
        action="decision.reject",
        target=str(decision_id),
        after={"reason": reason[:300]},
    )
    stack.hub.publish(tenant, "decision", {"decision_id": str(decision_id), "rejected": True})
    return {"status": "rejected"}


Direction = Literal["buy", "sell"]
