"""Compliance gates, plan usage, privacy and the operator console (FR-M11-05/06/08/09/10).

Nothing here trades. It decides whether trading may be switched on (documents accepted, jurisdiction declared, region cleared), what a
plan allows, and how a person gets their data out or off the platform.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import Field
from sqlalchemy import func, select

from app.api.common import Body, stack_dep
from app.api.security import require
from app.composition import Stack
from app.platform import audit
from app.platform.auth import Permission
from app.platform.billing import BillingError, parse_provider_headers
from app.platform.compliance import DOCUMENTS, ComplianceError, legal_text, suggest_jurisdiction
from app.platform.db.models import Strategy
from app.platform.privacy import PrivacyError

router = APIRouter(prefix="/api/v1", tags=["governance"])


# ---- compliance --------------------------------------------------------------------------------------------------------------------------
@router.get("/compliance")
async def compliance_status(request: Request, stack: Stack = Depends(stack_dep)) -> dict[str, Any]:
    principal = require(request, Permission.READ)
    detected = suggest_jurisdiction(
        {k.lower(): v for k, v in request.headers.items()}, request.query_params.get("tz")
    )
    return await stack.compliance.status(principal.tenant_id, detected=detected)


@router.get("/compliance/documents/{document}")
async def document_text(document: str, request: Request) -> dict[str, str]:
    require(request, Permission.READ)
    legal_dir = request.app.state.settings.legal_dir
    try:
        text = legal_text(Path(legal_dir) if legal_dir else None, document)
    except ComplianceError as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc
    return {"document": document, "version": DOCUMENTS[document], "text": text}


class AcceptBody(Body):
    document: str = Field(max_length=40)
    version: str = Field(max_length=20)


@router.post("/compliance/accept")
async def accept_document(
    body: AcceptBody, request: Request, stack: Stack = Depends(stack_dep)
) -> dict[str, Any]:
    principal = require(request, Permission.COMPLIANCE_ACCEPT)
    await stack.compliance.accept(
        principal.tenant_id, principal.user_id, body.document, body.version, actor=principal.actor
    )
    return await stack.compliance.status(principal.tenant_id)


class JurisdictionBody(Body):
    jurisdiction: str = Field(min_length=2, max_length=2)


@router.post("/compliance/jurisdiction")
async def declare_jurisdiction(
    body: JurisdictionBody, request: Request, stack: Stack = Depends(stack_dep)
) -> dict[str, Any]:
    principal = require(request, Permission.COMPLIANCE_ACCEPT)
    await stack.compliance.declare_jurisdiction(
        principal.tenant_id, body.jurisdiction, actor=principal.actor
    )
    return await stack.compliance.status(principal.tenant_id)


class OverrideBody(Body):
    venue: str = Field(max_length=16)
    allowed: bool
    reference: str = Field(max_length=300)


@router.post("/compliance/override")
async def region_override(
    body: OverrideBody, request: Request, stack: Stack = Depends(stack_dep)
) -> dict[str, Any]:
    """Operator clearance of a venue for this tenant, with the written reference that justifies it."""
    principal = require(request, Permission.ADMIN_CONSOLE)
    await stack.compliance.set_override(
        principal.tenant_id, body.venue, body.allowed, body.reference, actor=principal.actor
    )
    return await stack.compliance.status(principal.tenant_id)


# ---- first-run guide (FR-M11-12: the same code, one owner; real money starts OFF) ---------------------------------------------------------------
@router.get("/onboarding")
async def onboarding(request: Request, stack: Stack = Depends(stack_dep)) -> dict[str, Any]:
    """What a new installation still needs, in the order a careful person would do it. Real-money trading is never a step: it stays off."""
    principal = require(request, Permission.READ)
    tenant = principal.tenant_id
    settings = stack.settings
    status = await stack.compliance.status(tenant)
    steps: list[dict[str, Any]] = []

    def step(id_: str, label: str, done: bool, detail: str, *, required: bool = True) -> None:
        steps.append(
            {"id": id_, "label": label, "done": done, "detail": detail, "required": required}
        )

    if stack.local_auth is not None:
        mfa = await stack.local_auth.mfa_enabled(principal.user_id)
        step(
            "mfa",
            "Turn on two-factor sign-in",
            mfa,
            "Needed before anything can go live." if not mfa else "On.",
            required=False,
        )
    step(
        "limits",
        "Set your risk limits",
        await stack.limits.has_record(tenant),
        "Nothing may trade until you say which instruments are allowed.",
    )
    async with stack.db.session(tenant) as s:
        strategies = int((await s.execute(select(func.count()).select_from(Strategy))).scalar_one())
    step(
        "strategy",
        "Create a strategy and start it on paper",
        strategies > 0,
        "Paper trading uses a simulated account.",
    )
    step(
        "country",
        "Say which country you trade from",
        status["jurisdiction"] is not None,
        "Used to decide which venues may ever go live.",
        required=False,
    )
    docs_ok = all(d["accepted"] for d in status["documents"] if d["required_for_live"])
    step(
        "documents",
        "Read the terms and the risk disclosure",
        docs_ok,
        "Needed before real money.",
        required=False,
    )
    channel = bool(settings.telegram_chat_id or settings.smtp_host)
    step(
        "notifications",
        "Set up an alert channel",
        channel,
        "Telegram or e-mail, so approvals and vetoes reach you.",
        required=False,
    )
    live_off = not settings.live_execution_enabled
    return {
        "steps": steps,
        "complete": all(x["done"] for x in steps if x["required"]),
        "live_trading_off": live_off,
        "live_note": "Real-money trading is switched off. It can only be enabled by the operator, per strategy, after paper evidence."
        if live_off
        else "Real-money trading is enabled on this installation.",
    }


# ---- plans and usage ---------------------------------------------------------------------------------------------------------------------
@router.get("/usage")
async def usage(request: Request, stack: Stack = Depends(stack_dep)) -> dict[str, Any]:
    principal = require(request, Permission.READ)
    return {
        "plan": (await stack.quotas.plan_of(principal.tenant_id)).as_dict(),
        "usage": await stack.quotas.usage(principal.tenant_id),
    }


class PlanBody(Body):
    plan: str = Field(max_length=40)


@router.post("/admin/plan")
async def set_plan(
    body: PlanBody, request: Request, stack: Stack = Depends(stack_dep)
) -> dict[str, Any]:
    principal = require(request, Permission.ADMIN_CONSOLE)
    before = (await stack.quotas.plan_of(principal.tenant_id)).name
    plan = await stack.quotas.set_plan(principal.tenant_id, body.plan)
    await audit.append(
        stack.db,
        principal.tenant_id,
        stack.clock,
        stack.ids,
        actor=principal.actor,
        action="plan.changed",
        target=plan.name,
        before={"plan": before},
        after={"plan": plan.name},
    )
    return plan.as_dict()


@router.get("/admin/overview")
async def admin_overview(request: Request, stack: Stack = Depends(stack_dep)) -> dict[str, Any]:
    """Tenant status and health for the operator: no trading data, no secrets."""
    principal = require(request, Permission.ADMIN_CONSOLE)
    async with stack.db.session(principal.tenant_id) as s:
        result = await audit.AuditLog(s, stack.clock, stack.ids).verify()
    states = stack.supervisor.status()
    return {
        "tenant_id": str(principal.tenant_id),
        "plan": (await stack.quotas.plan_of(principal.tenant_id)).as_dict(),
        "usage": await stack.quotas.usage(principal.tenant_id),
        "services": {s.name: s.state.value for s in states},
        "audit_chain_ok": result.ok,
        "audit_entries": result.checked,
        "compliance": await stack.compliance.status(principal.tenant_id),
    }


@router.post("/billing/webhooks/{provider}")
async def billing_webhook(
    provider: str, request: Request, stack: Stack = Depends(stack_dep)
) -> dict[str, str]:
    """Signed provider callbacks (no login). A change of plan happens only for a correctly signed event naming a known tenant and plan."""
    handler = stack.billing.get(provider)
    if handler is None:
        raise HTTPException(status_code=404, detail="unknown billing provider")
    body = await request.body()
    if len(body) > 65536:
        raise HTTPException(status_code=413, detail="payload too large")
    try:
        event = handler.verify_and_parse(body, parse_provider_headers(request.headers))
    except BillingError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    if event.kind == "ignored" or event.tenant_id is None:
        return {"status": "ignored"}
    try:
        tenant = uuid.UUID(event.tenant_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid tenant") from exc
    plan = (event.plan or "free") if event.kind == "subscription_active" else "free"
    await stack.quotas.set_plan(tenant, plan)
    await audit.append(
        stack.db,
        tenant,
        stack.clock,
        stack.ids,
        actor=f"system:billing:{provider}",
        action="plan.changed",
        target=plan,
        after={"event": event.event_id, "kind": event.kind},
    )
    return {"status": "applied", "plan": plan}


# ---- privacy -----------------------------------------------------------------------------------------------------------------------------
@router.get("/privacy/export")
async def export_data(request: Request, stack: Stack = Depends(stack_dep)) -> Response:
    """Everything stored for this account as one JSON file (credentials and tokens are never included)."""
    principal = require(request, Permission.DATA_EXPORT)
    data = await stack.privacy.export(principal.tenant_id)
    await audit.append(
        stack.db,
        principal.tenant_id,
        stack.clock,
        stack.ids,
        actor=principal.actor,
        action="privacy.export",
        target=str(principal.tenant_id),
        after={"tables": len(data["counts"])},
    )
    return Response(
        json.dumps(data, sort_keys=True),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="hnyzon-export.json"'},
    )


class EraseBody(Body):
    confirm_name: str = Field(max_length=200)


@router.post("/privacy/erase")
async def erase_data(
    body: EraseBody, request: Request, stack: Stack = Depends(stack_dep)
) -> dict[str, Any]:
    """Permanently delete the account's data, including the append-only journal and audit log. Needs MFA and the typed tenant name."""
    principal = require(request, Permission.DATA_ERASE)
    try:
        return await stack.privacy.erase_tenant(
            principal.tenant_id, confirm_name=body.confirm_name, requested_by=principal.actor
        )
    except PrivacyError as exc:
        raise HTTPException(status_code=409, detail=exc.message) from exc
