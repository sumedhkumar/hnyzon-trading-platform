"""Positions, orders, kill switch, reconciliation and the safety overview (FR-M10-01..03, FR-M7).

The overview is built around three questions a new user must answer in ten seconds: *Is the system safe? What did it decide? Why?*
``safety`` is a list of named checks with a plain-language verdict; it never says "ok" when a check could not be evaluated.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import Field
from sqlalchemy import func, select

from app.api.common import Body, actor_dep, clean, money, not_found, stack_dep, stamp
from app.api.decisions import status_of, summary_row
from app.api.deps import tenant_id_dep
from app.composition import Stack
from app.core.models import Position
from app.platform.db.models import (
    DecisionActionRow,
    DecisionRow,
    NotificationLogRow,
    OrderIntentRow,
    OutcomeRow,
    PositionRecord,
    RiskDecisionRow,
    Strategy,
    TriggerEventRow,
)
from app.platform.supervisor import ServiceState
from app.risk.killswitch import RELEASE_CONFIRMATION

router = APIRouter(prefix="/api/v1", tags=["trading"])
ENGAGE_CONFIRMATION = "ENGAGE"


def position_json(
    rec: PositionRecord, live: Position | None, strategy: str | None
) -> dict[str, Any]:
    return {
        "id": str(rec.id), "decision_id": str(rec.decision_id), "strategy": strategy, "instrument": rec.instrument, "venue": rec.venue, "environment": rec.environment,
        "side": rec.side, "qty": money(rec.qty), "entry_price": money(rec.entry_price), "sl": money(rec.sl), "tp": money(rec.tp), "status": rec.status,
        "opened_at": stamp(rec.opened_at), "closed_at": stamp(rec.closed_at), "close_price": money(rec.close_price), "close_reason": rec.close_reason,
        "risk_amount": money(rec.risk_amount), "unrealized_pnl": money(live.unrealized_pnl) if live else None, "origin": "system", "tag": rec.tag,
        "mgmt": clean(rec.mgmt_state or {}), "venue_position_id": rec.venue_position_id,
    }  # fmt: skip


@router.get("/positions")
async def positions(
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    status: Literal["open", "closed", "all"] = "open",
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    async with stack.db.session(tenant) as s:
        q = select(PositionRecord).order_by(PositionRecord.opened_at.desc()).limit(limit)
        if status != "all":
            q = q.where(PositionRecord.status == status)
        records = list((await s.execute(q)).scalars())
        names = {x.id: x.name for x in (await s.execute(select(Strategy))).scalars()}
    venue_positions: dict[str, Position] = {}
    untracked: list[dict[str, Any]] = []
    unreachable: list[str] = []
    known = {r.venue_position_id for r in records if r.venue_position_id}
    if status != "closed":
        for handle in stack.brokers.all():
            try:
                for p in await handle.broker.positions():
                    venue_positions[p.id] = p
                    if p.id not in known and not p.system_tagged:
                        untracked.append({
                            "venue_position_id": p.id, "broker": handle.key, "instrument": p.instrument, "side": p.side.value, "qty": money(p.qty), "entry_price": money(p.entry_price),
                            "unrealized_pnl": money(p.unrealized_pnl), "origin": "manual", "note": "Not opened by this platform. It is shown for completeness and is never touched by it.",
                        })  # fmt: skip
            except Exception as exc:
                unreachable.append(f"{handle.key}: {type(exc).__name__}")
    items = [
        position_json(r, venue_positions.get(r.venue_position_id or ""), names.get(r.strategy_id))
        for r in records
    ]
    return {
        "items": items,
        "untracked": untracked,
        "unreachable_brokers": unreachable,
        "reconciliation": stack.reconciliation_state,
    }


@router.get("/orders")
async def orders(
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    from app.platform.db.models import OrderEvent, OrderRow

    async with stack.db.session(tenant) as s:
        intents = list(
            (
                await s.execute(
                    select(OrderIntentRow).order_by(OrderIntentRow.created_at.desc()).limit(limit)
                )
            ).scalars()
        )
        out = []
        for i in intents:
            order = (
                await s.execute(select(OrderRow).where(OrderRow.intent_id == i.id))
            ).scalar_one_or_none()
            last = None
            if order is not None:
                last = (
                    await s.execute(
                        select(OrderEvent)
                        .where(OrderEvent.order_id == order.id)
                        .order_by(OrderEvent.seq.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
            out.append({
                "intent_id": str(i.id), "decision_id": str(i.decision_id), "instrument": i.instrument, "venue": i.venue, "environment": i.environment, "side": i.side, "qty": money(i.qty),
                "sl": money(i.sl), "tp": money(i.tp), "created_at": stamp(i.created_at), "state": last.state if last else "created", "filled_qty": money(last.filled_qty) if last else "0",
                "reject_reason": last.reject_reason if last else None, "venue_order_id": last.venue_order_id if last else None,
            })  # fmt: skip
    return {"items": out}


class CloseBody(Body):
    reason: str = Field(default="manual", max_length=60)


class ReduceBody(Body):
    qty: Decimal = Field(gt=0)


class StopsBody(Body):
    sl: Decimal | None = Field(default=None, gt=0)
    tp: Decimal | None = Field(default=None, gt=0)


async def _record(stack: Stack, tenant: uuid.UUID, position_id: uuid.UUID) -> PositionRecord:
    async with stack.db.session(tenant) as s:
        rec = (
            await s.execute(select(PositionRecord).where(PositionRecord.id == position_id))
        ).scalar_one_or_none()
    if rec is None:
        raise not_found("position")
    if rec.status != "open" or not rec.venue_position_id:
        raise HTTPException(status_code=409, detail="the position is not open")
    return rec


def _broker_key(stack: Stack, rec: PositionRecord) -> str:
    for handle in stack.brokers.all():
        if handle.venue.value == rec.venue and handle.environment.value == rec.environment:
            return handle.key
    raise HTTPException(status_code=409, detail=f"no linked {rec.venue} account for this position")


@router.post("/positions/{position_id}/close")
async def close_position(
    position_id: uuid.UUID,
    body: CloseBody,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, str]:
    rec = await _record(stack, tenant, position_id)
    await stack.executor.close_position(
        tenant,
        _broker_key(stack, rec),
        rec.venue_position_id or "",
        reason=body.reason,
        actor=actor,
    )
    stack.hub.publish(tenant, "order", {"position_id": str(position_id), "closed": True})
    return {"status": "closed"}


@router.post("/positions/{position_id}/reduce")
async def reduce_position(
    position_id: uuid.UUID,
    body: ReduceBody,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, str]:
    rec = await _record(stack, tenant, position_id)
    if body.qty >= rec.qty:
        raise HTTPException(
            status_code=422, detail="reduce by less than the open quantity, or close the position"
        )
    await stack.executor.reduce_position(
        tenant, _broker_key(stack, rec), rec.venue_position_id or "", body.qty, actor=actor
    )
    return {"status": "reduced"}


@router.post("/positions/{position_id}/stops")
async def modify_stops(
    position_id: uuid.UUID,
    body: StopsBody,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, str]:
    if body.sl is None and body.tp is None:
        raise HTTPException(status_code=422, detail="give a stop loss, a take profit, or both")
    rec = await _record(stack, tenant, position_id)
    await stack.executor.modify_stops(
        tenant, _broker_key(stack, rec), rec.venue_position_id or "", body.sl, body.tp, actor=actor
    )
    return {"status": "modified"}


# ---- kill switch (FR-M10-03) -----------------------------------------------------------------------------------------------------------
class EngageBody(Body):
    reason: str = Field(min_length=3, max_length=200)
    confirm: Literal["ENGAGE"]
    strategy_id: uuid.UUID | None = None


class ReleaseBody(Body):
    confirm: str = Field(max_length=20)


@router.get("/kill-switch")
async def kill_switch_state(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    state = await stack.kill_switch.get(tenant)
    return {"engaged": state.engaged, "reason": state.reason, "engaged_by": state.engaged_by, "engaged_at": stamp(state.engaged_at), "released_by": state.released_by, "released_at": stamp(state.released_at),
            "release_confirmation": RELEASE_CONFIRMATION, "engage_confirmation": ENGAGE_CONFIRMATION}  # fmt: skip


@router.post("/kill-switch/engage")
async def engage_kill_switch(
    body: EngageBody,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    """Engage first (new entries stop instantly), then close ONLY positions this platform opened. Reports every position."""
    from app.notifications.events import EventType, NotificationEvent

    scope = "tenant" if body.strategy_id is None else f"strategy:{body.strategy_id}"
    result = await stack.executor.emergency_close(
        tenant, reason=body.reason, actor=actor, scope=scope
    )
    summary = result.summary
    stack.ops.kill_switch.labels(
        "swept_ok" if not summary.failed and not result.brokers_failed else "swept_partial"
    ).inc()
    stack.hub.publish(
        tenant,
        "kill_switch",
        {
            "engaged": True,
            "reason": body.reason,
            "closed": len(summary.closed),
            "failed": len(summary.failed),
        },
    )
    await stack.notify(
        tenant,
        NotificationEvent(
            EventType.KILL_SWITCH,
            "KILL SWITCH ENGAGED",
            (
                f"Reason: {body.reason}",
                f"Closed {len(summary.closed)} position(s), {len(summary.failed)} failed, {len(summary.skipped_untagged)} left alone (not opened by this platform)",
            ),
        ),
    )
    return {
        "engaged": True, "closed": list(summary.closed), "failed": [{"position": p, "error": e} for p, e in summary.failed], "left_alone": list(summary.skipped_untagged),
        "brokers_failed": list(result.brokers_failed), "elapsed_seconds": round(result.elapsed_seconds, 3),
    }  # fmt: skip


@router.post("/kill-switch/release")
async def release_kill_switch(
    body: ReleaseBody,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    from app.platform import audit

    state = await stack.kill_switch.release(tenant, actor=actor, confirmation=body.confirm)
    await audit.append(
        stack.db,
        tenant,
        stack.clock,
        stack.ids,
        actor=actor,
        action="kill_switch.release",
        target="tenant",
    )
    stack.hub.publish(tenant, "kill_switch", {"engaged": state.engaged})
    return {"engaged": state.engaged}


# ---- reconciliation ----------------------------------------------------------------------------------------------------------------------------
@router.get("/reconciliation")
async def reconciliation(stack: Stack = Depends(stack_dep)) -> dict[str, Any]:
    return stack.reconciliation_state or {
        "clean": None,
        "checked_at": None,
        "note": "no reconciliation has run yet",
    }


@router.post("/reconciliation/run")
async def reconcile_now(
    body: Body, stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    report = await stack.reconciler.run_once(tenant)
    state = {"clean": report.clean, "checked_at": report.checked_at.isoformat(), "orders_resolved": report.orders_resolved, "positions_closed": report.positions_closed,
             "mismatches": [{"kind": m.kind, "detail": m.detail, "severity": m.severity} for m in report.mismatches]}  # fmt: skip
    stack.reconciliation_state = state
    stack.ops.record_reconciliation(report.clean, stack.clock.now().timestamp())
    return state


async def _broker_row(handle: Any) -> dict[str, Any]:
    """One linked account: is it reachable, and what does it actually hold (balance, equity, today's realised P&L)."""
    try:
        health = await handle.broker.healthcheck()
        ok, detail = health.ok, health.detail or "reachable"
    except Exception as exc:
        ok, detail = False, f"unreachable ({type(exc).__name__})"
    row: dict[str, Any] = {
        "key": handle.key,
        "venue": handle.venue.value,
        "environment": handle.environment.value,
        "label": handle.label,
        "connected": ok,
        "detail": detail,
        "account_ref": handle.account_ref,
        "account": None,
    }
    if ok:
        try:
            acct = await asyncio.wait_for(handle.broker.account(), timeout=8)
            row["account"] = {
                "currency": acct.currency,
                "balance": str(acct.balance),
                "equity": str(acct.equity),
                "realized_pnl_today": str(acct.realized_pnl_today),
                "floating_pnl": str(acct.floating_pnl),
                "free_margin": None if acct.free_margin is None else str(acct.free_margin),
                "as_of": acct.as_of.isoformat(),
            }
        except Exception as exc:
            row["detail"] = f"{detail}; balance unavailable ({type(exc).__name__})"
    return row


# ---- overview ---------------------------------------------------------------------------------------------------------------------------------------
@router.get("/overview")
async def overview(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    now = stack.clock.now()
    settings = stack.settings
    ks = await stack.kill_switch.get(tenant)
    checks: list[dict[str, Any]] = []

    def check(
        id_: str, label: str, ok: bool | None, detail: str, *, blocking: bool = False
    ) -> None:
        checks.append({"id": id_, "label": label, "ok": ok, "detail": detail, "blocking": blocking})

    check(
        "kill_switch",
        "Kill switch",
        not ks.engaged,
        f"ENGAGED by {ks.engaged_by}: {ks.reason}"
        if ks.engaged
        else "Not engaged; trading is allowed by this switch",
        blocking=ks.engaged,
    )
    check(
        "environment",
        "Environment",
        settings.environment.value != "LIVE" or settings.live_execution_enabled,
        f"{settings.environment.value}"
        + (" (real money)" if settings.environment.value == "LIVE" else " (no real money)"),
    )
    brokers = list(await asyncio.gather(*(_broker_row(h) for h in stack.brokers.all())))
    check(
        "brokers",
        "Broker connections",
        all(b["connected"] for b in brokers),
        f"{sum(1 for b in brokers if b['connected'])} of {len(brokers)} reachable",
        blocking=not any(b["connected"] for b in brokers),
    )
    recon = stack.reconciliation_state
    check(
        "reconciliation",
        "Reconciliation",
        None if recon is None else bool(recon.get("clean")),
        "not run yet"
        if recon is None
        else ("clean at " + str(recon.get("checked_at")))
        if recon.get("clean")
        else "mismatches found - see Positions",
    )
    services = [
        {"name": s.name, "state": s.state.value, "detail": s.describe(), "critical": s.critical}
        for s in stack.supervisor.status()
    ]
    check(
        "services",
        "Background services",
        None if not services else all(s["state"] == "running" for s in services),
        "supervisors are not running"
        if not services
        else ", ".join(f"{s['name']}={s['state']}" for s in services),
        blocking=any(s["critical"] and s["state"] == "failed" for s in services),
    )
    channels = [c for c in stack.notifications._channels if c != "webpush"]
    check(
        "notifications",
        "Alerts reach you",
        bool(channels),
        "channels: " + ", ".join(channels)
        if channels
        else "no Telegram or e-mail channel is configured - alerts only appear in this window",
    )
    limits = (
        await stack.limits.get(tenant)
    ).effective  # NOT inside the session below: nested sessions can exhaust the pool under load
    async with stack.db.session(tenant) as s:
        failed_24h = (
            await s.execute(
                select(func.count())
                .select_from(NotificationLogRow)
                .where(
                    NotificationLogRow.status == "failed",
                    NotificationLogRow.created_at >= now - timedelta(hours=24),
                )
            )
        ).scalar_one()
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        decisions = list(
            (
                await s.execute(
                    select(DecisionRow)
                    .where(DecisionRow.created_at >= day_start)
                    .order_by(DecisionRow.created_at.desc())
                )
            ).scalars()
        )
        recent = decisions[:6]
        triggers = (
            {
                t.id: t
                for t in (
                    await s.execute(
                        select(TriggerEventRow).where(
                            TriggerEventRow.id.in_([d.trigger_id for d in recent])
                        )
                    )
                ).scalars()
            }
            if recent
            else {}
        )
        strategies = {x.id: x for x in (await s.execute(select(Strategy))).scalars()}
        risks = (
            {
                r.decision_id: r
                for r in (
                    await s.execute(
                        select(RiskDecisionRow).where(
                            RiskDecisionRow.decision_id.in_([d.id for d in decisions])
                        )
                    )
                ).scalars()
            }
            if decisions
            else {}
        )
        intents = (
            {
                i.decision_id
                for i in (
                    await s.execute(
                        select(OrderIntentRow).where(
                            OrderIntentRow.decision_id.in_([d.id for d in decisions])
                        )
                    )
                ).scalars()
            }
            if decisions
            else set()
        )
        actions = (
            {
                a.decision_id: a
                for a in (
                    await s.execute(
                        select(DecisionActionRow).where(
                            DecisionActionRow.decision_id.in_([d.id for d in decisions])
                        )
                    )
                ).scalars()
            }
            if decisions
            else {}
        )
        pnl_r = (
            await s.execute(
                select(func.coalesce(func.sum(OutcomeRow.r_multiple), 0)).where(
                    OutcomeRow.closed_at >= day_start
                )
            )
        ).scalar_one()
        open_positions = (
            await s.execute(
                select(func.count())
                .select_from(PositionRecord)
                .where(PositionRecord.status == "open")
            )
        ).scalar_one()
    check(
        "risk_limits",
        "Risk limits",
        bool(limits.allowed_instruments),
        "allowed instruments: " + ", ".join(limits.allowed_instruments)
        if limits.allowed_instruments
        else "no instrument is allowed yet, so nothing can trade - add one under Settings > Risk limits",
    )
    pending = [
        d
        for d in decisions
        if status_of(d, risks.get(d.id), d.id in intents, actions.get(d.id), "ai_filter")[0]
        == "awaiting_confirmation"
        and now - d.created_at <= timedelta(minutes=30)
    ]
    calibration = []
    for st in strategies.values():
        row = await stack.calibration.latest(tenant, st.id)
        calibration.append(
            {
                "strategy": st.name,
                "state": st.state,
                "status": row.status if row else "not_calibrated",
                "ece": money(row.ece) if row else None,
                "samples": row.samples if row else 0,
            }
        )
    blocking = [c for c in checks if c["blocking"]]
    attention = [c for c in checks if c["ok"] is False or c["ok"] is None]
    level = "blocked" if blocking else "attention" if attention else "ok"
    headline = {
        "ok": "All checks pass. The system is safe to run.",
        "attention": f"{len(attention)} item(s) need attention; nothing is blocking.",
        "blocked": "Trading is blocked: " + "; ".join(c["label"] for c in blocking),
    }[level]
    return {
        "safety": {"level": level, "headline": headline, "checks": checks},
        "environment": settings.environment.value, "live_execution_enabled": settings.live_execution_enabled,
        "kill_switch": {"engaged": ks.engaged, "reason": ks.reason, "by": ks.engaged_by, "at": stamp(ks.engaged_at)},
        "brokers": brokers, "services": services,
        "today": {"decisions": len(decisions), "taken": sum(1 for d in decisions if d.take), "executed": sum(1 for d in decisions if d.id in intents), "vetoed": sum(1 for d in decisions if d.id in risks and risks[d.id].action == "veto"),
                  "pnl_r": money(Decimal(str(pnl_r))), "open_positions": open_positions, "llm_usd": money((await stack.usage.day_cost(tenant)).priced_cost_usd)},
        "pending_approvals": [str(d.id) for d in pending], "recent_decisions": [summary_row(d, triggers.get(d.trigger_id), strategies.get(d.strategy_id), risks.get(d.id), d.id in intents, actions.get(d.id)) for d in recent],
        "calibration": calibration, "auto_strategies": [st.name for st in strategies.values() if (st.config or {}).get("execution_mode") == "auto" and st.state in ("paper", "live")],
        "notifications_failed_24h": failed_24h, "running_services_healthy": all(s["state"] == ServiceState.RUNNING.value for s in services) if services else None,
    }  # fmt: skip
