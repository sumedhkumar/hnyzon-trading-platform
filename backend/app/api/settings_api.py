"""Settings: risk limits, brokers, secrets, notifications, integrity, jobs and services (FR-M10, FR-M11-04, FR-M12).

Principles enforced here: system caps are read-only; limits can be tightened at once but loosening waits out a cooling-off period
(policy in ``risk.limits_policy``); secrets are write-only (the API says whether one is set, never what it is); linking a broker
verifies the account and refuses keys that could move money out.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import Field, ValidationError
from sqlalchemy import select

from app.api.common import Body, actor_dep, clean, stack_dep, stamp
from app.api.deps import tenant_id_dep
from app.api.security import require
from app.brokers.errors import BrokerError
from app.brokers.factory import REQUIRED_FIELDS, account_key, vault_refs
from app.brokers.linking import link_broker
from app.composition import Stack
from app.core.enums import Environment, Venue
from app.notifications.events import EventType, NotificationEvent
from app.notifications.service import KNOWN_CHANNELS, EventPref
from app.platform import audit
from app.platform.auth import Permission
from app.platform.db.models import AuditLogRow, BrokerAccount, PositionRecord, PushSubscriptionRow
from app.risk.limits import SYSTEM_HARD_CAP_RISK_PCT, RiskLimits

router = APIRouter(prefix="/api/v1", tags=["settings"])
SECRET_NAMES = {
    "anthropic:api_key": "Anthropic API key (LLM)",
    "llm:api_key": "OpenAI-compatible LLM key",
    "telegram:bot_token": "Telegram bot token",
    "smtp:password": "SMTP password",
    "webpush:vapid_private_key": "Web push (VAPID) private key",
}


# ---- risk limits ---------------------------------------------------------------------------------------------------------------------
def limits_json(record: Any) -> dict[str, Any]:
    return {
        "effective": clean(record.effective.model_dump(mode="json")),
        "pending": [{"field": p.field, "new_value": clean(p.new_value), "requested_by": p.requested_by, "requested_at": stamp(p.requested_at), "effective_at": stamp(p.effective_at)} for p in record.pending],
        "system_caps": {"risk_pct_max": str(SYSTEM_HARD_CAP_RISK_PCT), "note": "No setting can exceed the system risk cap; it is not editable."},
        "read_only": ["system_caps"],
    }  # fmt: skip


@router.get("/settings/limits")
async def get_limits(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    return limits_json(await stack.limits.get(tenant))


class LimitsBody(Body):
    changes: dict[str, Any] = Field(min_length=1)


@router.put("/settings/limits")
async def put_limits(
    body: LimitsBody,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    """Tightening applies immediately; loosening is queued behind the cooling-off period. The response says which happened."""
    current = (await stack.limits.get(tenant)).effective
    try:
        proposed = RiskLimits.model_validate({**current.model_dump(), **body.changes})
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail="; ".join(
                f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()[:5]
            ),
        ) from None
    if not await stack.limits.has_record(
        tenant
    ):  # first-time setup: nothing to protect yet, so no cooling-off
        record = await stack.limits.initialise(tenant, proposed, actor=actor)
        return {
            **limits_json(record),
            "events": [{"field": "*", "decision": "initial_setup", "old": None, "new": None}],
        }
    record, events = await stack.limits.propose(tenant, proposed, actor=actor)
    return {
        **limits_json(record),
        "events": [
            {"field": e.field, "decision": e.decision, "old": clean(e.old), "new": clean(e.new)}
            for e in events
        ],
    }


# ---- brokers ---------------------------------------------------------------------------------------------------------------------------
@router.get("/settings/brokers")
async def list_brokers(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    items = []
    for handle in stack.brokers.all():
        try:
            health = await handle.broker.healthcheck()
            ok, detail = health.ok, health.detail or "reachable"
        except Exception as exc:
            ok, detail = False, f"unreachable ({type(exc).__name__})"
        items.append(
            {
                "key": handle.key,
                "venue": handle.venue.value,
                "environment": handle.environment.value,
                "label": handle.label,
                "account_ref": handle.account_ref,
                "connected": ok,
                "detail": detail,
            }
        )
    return {
        "items": items,
        "required_fields": {v.value: list(f) for v, f in REQUIRED_FIELDS.items()},
        "live_execution_enabled": stack.settings.live_execution_enabled,
    }


class LinkBody(Body):
    venue: Venue
    environment: Environment
    label: str = Field(min_length=2, max_length=100)
    credentials: dict[str, str] = Field(default_factory=dict)
    attest_trade_only: bool = False
    live_acknowledged: bool = False


@router.post("/settings/brokers", status_code=201)
async def link(
    body: LinkBody,
    request: Request,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    """Verify and link a broker account. Secrets go straight to the vault; a failed verification leaves nothing behind."""
    if body.venue in (Venue.PAPER, Venue.YFINANCE):
        raise HTTPException(
            status_code=422, detail="the paper account is built in; there is nothing to link"
        )
    live_account = body.environment is Environment.LIVE
    if live_account:
        require(
            request, Permission.PROMOTE_LIVE
        )  # linking a real-money account needs MFA like going live does
    await stack.quotas.check_broker(tenant, live=live_account)
    if body.venue is Venue.MT5 and any(h.venue is Venue.MT5 for h in stack.brokers.all()):
        raise HTTPException(
            status_code=409,
            detail="this installation drives one MT5 account at a time; unlink the linked MT5 account first",
        )
    needed = REQUIRED_FIELDS[body.venue]
    missing = [f for f in needed if not body.credentials.get(f)]
    if missing:
        raise HTTPException(
            status_code=422, detail=f"missing credential field(s): {', '.join(missing)}"
        )
    if body.environment is Environment.LIVE and not stack.settings.live_execution_enabled:
        raise HTTPException(
            status_code=409,
            detail="live accounts cannot be linked while HNYZON_LIVE_EXECUTION_ENABLED is false",
        )
    account_id = stack.ids.new_id()
    refs = vault_refs(body.venue, account_id)
    stored: list[str] = []
    try:
        for field, ref in refs.items():
            await stack.vault.put_secret(ref, body.credentials[field])
            stored.append(ref)
        broker = stack.broker_factory(body.venue, body.environment, tenant, refs)
        key = account_key(body.venue, account_id)
        result = await link_broker(
            stack.brokers,
            key,
            broker,
            body.venue,
            body.environment,
            label=body.label,
            attest_trade_only=body.attest_trade_only,
            live_acknowledged=body.live_acknowledged,
            record=lambda action, details: _record(stack, tenant, actor, key, action, details),
        )
    except BrokerError as exc:
        for ref in stored:
            await stack.vault.revoke(ref)
        raise HTTPException(status_code=422, detail=exc.message) from None
    except Exception:
        for ref in stored:
            await stack.vault.revoke(ref)
        raise
    async with stack.db.session(tenant) as s:
        s.add(BrokerAccount(id=account_id, tenant_id=tenant, venue=body.venue.value, env=body.environment.value.lower(), label=body.label, key_ref=str(account_id), account_ref_masked=result.handle.account_ref, created_at=stack.clock.now()))  # fmt: skip
    return {
        "key": key,
        "venue": body.venue.value,
        "environment": body.environment.value,
        "account_ref": result.handle.account_ref,
        "warnings": list(result.warnings),
    }


async def _record(
    stack: Stack, tenant: uuid.UUID, actor: str, key: str, action: str, details: dict[str, object]
) -> None:
    await audit.append(
        stack.db,
        tenant,
        stack.clock,
        stack.ids,
        actor=actor,
        action=action,
        target=key,
        after=details,
    )


@router.delete("/settings/brokers/{key}")
async def unlink(
    key: str,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, str]:
    if key == "paper":
        raise HTTPException(status_code=409, detail="the built-in paper account cannot be removed")
    try:
        handle = stack.brokers.get(key)
    except BrokerError:
        raise HTTPException(status_code=404, detail="unknown broker") from None
    async with stack.db.session(tenant) as s:
        open_here = (
            (
                await s.execute(
                    select(PositionRecord).where(
                        PositionRecord.status == "open", PositionRecord.venue == handle.venue.value
                    )
                )
            )
            .scalars()
            .first()
        )
        row = next(
            (
                r
                for r in (
                    await s.execute(
                        select(BrokerAccount).where(BrokerAccount.venue == handle.venue.value)
                    )
                ).scalars()
                if account_key(Venue(r.venue), r.id) == key
            ),
            None,
        )
    if open_here is not None:
        raise HTTPException(
            status_code=409, detail="close the open positions on this account before unlinking it"
        )
    if row is not None:
        for ref in vault_refs(handle.venue, row.id).values():
            await stack.vault.revoke(ref)
        async with stack.db.session(tenant) as s:
            await s.delete(
                (
                    await s.execute(select(BrokerAccount).where(BrokerAccount.id == row.id))
                ).scalar_one()
            )
    stack.brokers._handles.pop(key, None)
    await audit.append(
        stack.db, tenant, stack.clock, stack.ids, actor=actor, action="broker.unlink", target=key
    )
    return {"status": "unlinked"}


# ---- secrets (write-only) -----------------------------------------------------------------------------------------------------------
@router.get("/settings/secrets")
async def list_secrets(stack: Stack = Depends(stack_dep)) -> dict[str, Any]:
    out = []
    for name, label in SECRET_NAMES.items():
        try:
            await stack.vault.get_secret(name)
            present = True
        except Exception:
            present = False
        out.append({"name": name, "label": label, "set": present})
    return {"items": out}


class SecretBody(Body):
    value: str = Field(min_length=1, max_length=2000)


@router.put("/settings/secrets/{name:path}")
async def put_secret(
    name: str,
    body: SecretBody,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    if name not in SECRET_NAMES:
        raise HTTPException(status_code=404, detail="unknown secret name")
    await stack.vault.put_secret(name, body.value)
    await audit.append(
        stack.db, tenant, stack.clock, stack.ids, actor=actor, action="secret.set", target=name
    )
    return {"name": name, "set": True}


@router.delete("/settings/secrets/{name:path}")
async def delete_secret(
    name: str,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    if name not in SECRET_NAMES:
        raise HTTPException(status_code=404, detail="unknown secret name")
    await stack.vault.revoke(name)
    await audit.append(
        stack.db, tenant, stack.clock, stack.ids, actor=actor, action="secret.revoke", target=name
    )
    return {"name": name, "set": False}


# ---- notifications ------------------------------------------------------------------------------------------------------------------------
@router.get("/settings/notifications")
async def notification_settings(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    prefs = await stack.prefs.all(tenant)
    recent = await stack.notifications.recent(tenant, 30)
    return {
        "events": [{"event": name, "enabled": p.enabled, "channels": list(p.channels), "mask_amounts": p.mask_amounts} for name, p in prefs.items()],
        "channels": {"configured": sorted(c for c in stack.notifications._channels if c != "webpush"), "known": list(KNOWN_CHANNELS)},
        "recent": [{"event": r.event_type, "channel": r.channel, "status": r.status, "error": r.error, "title": r.title, "at": stamp(r.created_at)} for r in recent],
        "approval_links": stack.approvals is not None,
    }  # fmt: skip


class PrefBody(Body):
    enabled: bool
    channels: list[str] = Field(default_factory=lambda: ["telegram"])
    mask_amounts: bool = False


@router.put("/settings/notifications/{event}")
async def set_notification(
    event: EventType,
    body: PrefBody,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    try:
        await stack.prefs.set(
            tenant, event, EventPref(body.enabled, tuple(body.channels), body.mask_amounts)
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    await audit.append(
        stack.db,
        tenant,
        stack.clock,
        stack.ids,
        actor=actor,
        action="notifications.pref",
        target=event.value,
        after=body.model_dump(),
    )
    return {"event": event.value, **body.model_dump()}


@router.post("/settings/notifications/test")
async def test_notification(
    body: Body, stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    """Send a harmless test message through every configured channel so a broken one shows up before it matters."""
    report = await stack.notifications.emit(
        tenant,
        NotificationEvent(
            EventType.SESSION_BRIEF,
            "Test notification",
            ("If you can read this, alerts reach you.",),
        ),
        force=True,
    )
    return {"sent": report.sent, "failed": report.failed, "skipped": report.skipped}


class PushBody(Body):
    endpoint: str = Field(min_length=10, max_length=1000)
    p256dh: str = Field(min_length=4, max_length=200)
    auth: str = Field(min_length=4, max_length=100)


@router.post("/settings/push-subscriptions", status_code=201)
async def subscribe_push(
    body: PushBody, stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, str]:
    async with stack.db.session(tenant) as s:
        existing = (
            await s.execute(
                select(PushSubscriptionRow).where(PushSubscriptionRow.endpoint == body.endpoint)
            )
        ).scalar_one_or_none()
        if existing is None:
            s.add(
                PushSubscriptionRow(
                    id=stack.ids.new_id(),
                    tenant_id=tenant,
                    endpoint=body.endpoint,
                    p256dh=body.p256dh,
                    auth=body.auth,
                    created_at=stack.clock.now(),
                )
            )
    return {"status": "subscribed"}


# ---- integrity, activity, jobs, services, status ----------------------------------------------------------------------------------------------
@router.get("/audit/verify")
async def verify_audit(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    async with stack.db.session(tenant) as s:
        result = await audit.AuditLog(s, stack.clock, stack.ids).verify()
    return {
        "ok": result.ok,
        "checked": result.checked,
        "first_broken_seq": result.first_broken_seq,
        "reason": result.reason,
    }


@router.get("/audit")
async def recent_audit(
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    async with stack.db.session(tenant) as s:
        rows = list(
            (
                await s.execute(select(AuditLogRow).order_by(AuditLogRow.seq.desc()).limit(limit))
            ).scalars()
        )
    return {
        "items": [
            {
                "seq": r.seq,
                "at": stamp(r.ts),
                "actor": r.actor,
                "action": r.action,
                "target": r.target,
                "after": clean(r.after),
            }
            for r in rows
        ]
    }


@router.get("/jobs")
async def jobs(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    return {
        "items": [
            {
                "name": j.name,
                "description": j.description,
                "last_status": j.last_status,
                "last_started": stamp(j.last_started),
                "last_finished": stamp(j.last_finished),
                "last_detail": j.last_detail,
                "next_due": stamp(j.next_due),
            }
            for j in await stack.scheduler.status(tenant)
        ]
    }


@router.post("/jobs/{name}/run")
async def run_job(
    name: str,
    body: Body,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
) -> dict[str, Any]:
    if name not in stack.scheduler.names:
        raise HTTPException(status_code=404, detail="unknown job")
    result = await stack.scheduler.run_now(tenant, name)
    if result is None:
        raise HTTPException(status_code=409, detail="the job is already running")
    return {"job": result.job, "status": result.status, "detail": result.detail}


@router.get("/services")
async def services(stack: Stack = Depends(stack_dep)) -> dict[str, Any]:
    return {
        "items": [
            {
                "name": s.name,
                "state": s.state.value,
                "since": stamp(s.since),
                "restarts": s.restarts,
                "last_error": s.last_error,
                "next_attempt_at": stamp(s.next_attempt_at),
                "critical": s.critical,
                "detail": s.describe(),
            }
            for s in stack.supervisor.status()
        ]
    }


@router.get("/status")
async def public_status(stack: Stack = Depends(stack_dep)) -> dict[str, Any]:
    """Status-page stub (FR-M12-08): no tenant data, safe to expose."""
    states = stack.supervisor.status()
    degraded = [s.name for s in states if s.state.value != "running"]
    return {
        "status": "degraded" if degraded else "operational",
        "services": {s.name: s.state.value for s in states},
        "degraded": degraded,
    }
