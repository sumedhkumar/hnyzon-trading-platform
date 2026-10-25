"""Trigger endpoints (FR-M2-02, M2-09): webhook ingress, manual trigger, inbox, SSE stream, credentials.

Webhook failure responses are deliberately uniform: every authentication failure is the same 401 (the
precise reason goes to logs/metrics only). Rate-limit responses say WHICH limit and WHEN to retry.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, or_, select

from app.api.deps import tenant_id_dep
from app.api.errors import error_body
from app.api.sse import sse_response
from app.core.logging import get_logger
from app.platform.db.models import TriggerEventRow, TriggerStatusHistory
from app.triggers.auth import PayloadTooLargeError, WebhookAuthError, tenant_of_credential
from app.triggers.bus import StatusEvent, parse_cursor
from app.triggers.credentials import (
    CredentialNotFoundError,
    create_credential,
    list_credentials,
    revoke_credential,
    rotate_credential,
)
from app.triggers.ingest import IngestResult
from app.triggers.normalize import TriggerRejectedError, normalize_manual, normalize_webhook
from app.triggers.runtime import TriggerRuntime

log = get_logger(__name__)
router = APIRouter(prefix="/api/v1", tags=["triggers"])


def runtime(request: Request) -> TriggerRuntime:
    rt: TriggerRuntime | None = request.app.state.triggers
    if rt is None:  # pragma: no cover - create_app always installs one
        raise RuntimeError("trigger engine is not running")
    return rt


def _client_ip(request: Request) -> str:
    # Starlette already applies --proxy-headers when uvicorn is told which proxies to trust.
    return request.client.host if request.client else "unknown"


def _ingest_response(result: IngestResult) -> JSONResponse:
    body: dict[str, Any] = {
        "outcome": result.outcome,
        "trigger_id": str(result.trigger_id) if result.trigger_id else None,
        "status": result.status,
        "reason": result.reason,
    }
    if result.outcome == "deduplicated":
        body["duplicate_count"] = result.duplicate_count
    if result.bypassed:
        body["bypassed"] = True
    status = 202 if result.outcome in ("accepted", "queued") else 200
    return JSONResponse(body, status_code=status)


def _limited(decision: Any, rt: TriggerRuntime) -> JSONResponse:
    rt.metrics.rate_limited.labels(decision.scope).inc()
    body = error_body(
        "rate_limited", decision.reason or "rate limited", scope=decision.scope,
        limit=decision.limit, retry_after=decision.retry_after,
    )  # fmt: skip
    return JSONResponse(body, status_code=429, headers={"Retry-After": str(decision.retry_after)})


@router.post("/webhooks/{credential_id}")
async def webhook(credential_id: str, request: Request) -> JSONResponse:
    rt = runtime(request)
    settings = request.app.state.settings
    ip = _client_ip(request)
    # 1) per-IP limit first: protects authentication itself from guessing floods
    ip_decision = await rt.limiter.check("ip", ip, settings.webhook_ip_rate_limit_per_minute)
    if not ip_decision.allowed:
        return _limited(ip_decision, rt)
    body = await request.body()
    # 2) authenticate (also enforces the body-size cap)
    try:
        auth = await rt.authenticator.authenticate(
            credential_id, body=body, headers=request.headers,
            query_token=request.query_params.get("token"),
        )  # fmt: skip
    except WebhookAuthError as exc:
        rt.metrics.auth_failures.labels(exc.reason).inc()
        log.warning("webhook_auth_failed", reason=exc.reason, ip=ip)
        return JSONResponse(error_body("unauthorized", "authentication failed"), status_code=401)
    except PayloadTooLargeError as exc:
        return JSONResponse(
            error_body("payload_too_large", exc.message, limit=exc.limit), status_code=413
        )
    # 3) per-tenant limit (known tenant now)
    tenant_decision = await rt.limiter.check(
        "tenant", str(auth.tenant_id), settings.webhook_rate_limit_per_minute
    )
    if not tenant_decision.allowed:
        return _limited(tenant_decision, rt)
    # 4) normalise + ingest; the response is the ack - LLM work happens later in the dispatcher
    try:
        signal = normalize_webhook(body, rt.master, rt.clock.now())
        result = await rt.ingestor.ingest(auth.tenant_id, signal)
    except TriggerRejectedError as exc:
        rt.metrics.ingested.labels("rejected").inc()
        return JSONResponse(error_body(exc.code, exc.message, reason=exc.reason), status_code=422)
    return _ingest_response(result)


class ManualTrigger(BaseModel):
    strategy: str
    instrument: str
    timeframe: str
    direction: Literal["buy", "sell"] | None = None


@router.post("/triggers")
async def manual_trigger(
    payload: ManualTrigger, request: Request, tenant_id: uuid.UUID = Depends(tenant_id_dep)
) -> JSONResponse:
    rt = runtime(request)
    try:
        signal = normalize_manual(payload.model_dump(), rt.master, rt.clock.now())
        result = await rt.ingestor.ingest(tenant_id, signal)
    except TriggerRejectedError as exc:
        return JSONResponse(error_body(exc.code, exc.message, reason=exc.reason), status_code=422)
    return _ingest_response(result)


def _row_json(row: TriggerEventRow) -> dict[str, Any]:
    return {
        "id": str(row.id), "strategy_id": str(row.strategy_id), "instrument": row.instrument,
        "timeframe": row.timeframe, "direction": row.direction, "source": row.source,
        "mode": row.mode, "effective_mode": row.mode_override or row.mode, "status": row.status,
        "status_reason": row.status_reason, "bar_time": row.bar_time.isoformat() if row.bar_time else None,
        "received_at": row.received_at.isoformat(), "duplicate_count": row.duplicate_count,
        "coalesced_into": str(row.coalesced_into) if row.coalesced_into else None,
    }  # fmt: skip


@router.get("/triggers/stream")
async def stream(
    request: Request,
    tenant_id: uuid.UUID = Depends(tenant_id_dep),
    last_event_id: str | None = Query(default=None, alias="last_event_id"),
) -> Any:
    """SSE of status changes. Resume with ``Last-Event-ID`` (header or ``last_event_id`` query)."""
    rt = runtime(request)
    cursor = request.headers.get("last-event-id") or last_event_id

    async def source() -> AsyncIterator[tuple[Any, ...]]:
        async with rt.bus.subscribe(tenant_id) as sub:
            seen: set[uuid.UUID] = set()
            parsed = parse_cursor(cursor) if cursor else None
            if parsed is not None:  # replay what happened while the client was away
                since, after_id = parsed
                async with rt.store.db.session(tenant_id) as s:
                    rows = (
                        await s.execute(
                            select(TriggerStatusHistory, TriggerEventRow)
                            .join(
                                TriggerEventRow,
                                TriggerEventRow.id == TriggerStatusHistory.trigger_id,
                            )
                            .where(
                                or_(
                                    TriggerStatusHistory.ts > since,
                                    and_(
                                        TriggerStatusHistory.ts == since,
                                        TriggerStatusHistory.id > after_id,
                                    ),
                                )
                            )
                            .order_by(TriggerStatusHistory.ts, TriggerStatusHistory.id)
                            .limit(500)
                        )
                    ).all()
                for h, ev in rows:
                    seen.add(h.id)
                    event = StatusEvent(h.tenant_id, h.trigger_id, h.id, h.seq, h.from_status,
                                        h.to_status, h.reason, h.ts, ev.instrument, ev.strategy_id)  # fmt: skip
                    yield "status", _event_json(event), event.cursor
            async for event in sub.events():
                if event.history_id in seen:
                    continue
                yield "status", _event_json(event), event.cursor
            yield "overflow", {"detail": "subscriber too slow; reconnect with Last-Event-ID"}

    return sse_response(source(), heartbeat=15.0)


def _event_json(event: StatusEvent) -> dict[str, Any]:
    return {
        "trigger_id": str(event.trigger_id), "instrument": event.instrument,
        "strategy_id": str(event.strategy_id), "seq": event.seq, "from": event.from_status,
        "to": event.to_status, "reason": event.reason, "ts": event.ts.isoformat(),
    }  # fmt: skip


@router.get("/triggers")
async def list_triggers(
    request: Request,
    tenant_id: uuid.UUID = Depends(tenant_id_dep),
    status: str | None = None,
    instrument: str | None = None,
    since: datetime | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    cursor: str | None = None,
) -> dict[str, Any]:
    rt = runtime(request)
    query = select(TriggerEventRow)
    if status:
        query = query.where(TriggerEventRow.status == status)
    if instrument:
        query = query.where(TriggerEventRow.instrument == rt.master.normalize(instrument))
    if since:
        query = query.where(TriggerEventRow.received_at >= since)
    if cursor:
        parsed = parse_cursor(cursor)
        if parsed is None:
            return JSONResponse(error_body("bad_cursor", "cursor is malformed"), status_code=422)  # type: ignore[return-value]
        ts, last_id = parsed
        query = query.where(
            or_(
                TriggerEventRow.received_at < ts,
                and_(TriggerEventRow.received_at == ts, TriggerEventRow.id < last_id),
            )
        )
    query = query.order_by(TriggerEventRow.received_at.desc(), TriggerEventRow.id.desc()).limit(
        limit + 1
    )
    async with rt.store.db.session(tenant_id) as s:
        rows = list((await s.execute(query)).scalars())
    page, more = rows[:limit], len(rows) > limit
    next_cursor = None
    if more and page:
        last = page[-1]
        next_cursor = f"{int(last.received_at.timestamp() * 1_000_000):020d}-{last.id}"
    return {"items": [_row_json(r) for r in page], "next_cursor": next_cursor}


@router.get("/triggers/{trigger_id}")
async def trigger_detail(
    trigger_id: uuid.UUID, request: Request, tenant_id: uuid.UUID = Depends(tenant_id_dep)
) -> Any:
    rt = runtime(request)
    async with rt.store.db.session(tenant_id) as s:
        row = (
            await s.execute(select(TriggerEventRow).where(TriggerEventRow.id == trigger_id))
        ).scalar_one_or_none()
        if row is None:
            return JSONResponse(error_body("not_found", "no such trigger"), status_code=404)
        history = (
            await s.execute(
                select(TriggerStatusHistory)
                .where(TriggerStatusHistory.trigger_id == trigger_id)
                .order_by(TriggerStatusHistory.seq)
            )
        ).scalars()
        return {
            **_row_json(row),
            "raw": row.raw,
            "history": [
                {
                    "seq": h.seq,
                    "from": h.from_status,
                    "to": h.to_status,
                    "reason": h.reason,
                    "ts": h.ts.isoformat(),
                }
                for h in history
            ],
        }


# ---- credentials ------------------------------------------------------------------------------
class NewCredential(BaseModel):
    label: str = Field(min_length=1, max_length=100)
    mode: Literal["token", "hmac"] = "token"


@router.post("/webhook-credentials", status_code=201)
async def create_cred(
    payload: NewCredential, request: Request, tenant_id: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    rt = runtime(request)
    created = await create_credential(
        rt.store.db,
        rt.vault,
        rt.clock,
        rt.ids,
        tenant_id,
        label=payload.label,
        mode=payload.mode,
        actor="api",
    )
    return {"credential_id": created.credential_id, "secret": created.secret, "mode": created.mode,
            "warning": "the secret is shown once; store it now"}  # fmt: skip


@router.get("/webhook-credentials")
async def list_creds(
    request: Request, tenant_id: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    rt = runtime(request)
    infos = await list_credentials(rt.store.db, tenant_id)
    return {"items": [
        {"credential_id": i.credential_id, "label": i.label, "mode": i.mode,
         "created_at": i.created_at.isoformat(), "revoked_at": i.revoked_at.isoformat() if i.revoked_at else None,
         "last_used_at": i.last_used_at.isoformat() if i.last_used_at else None}
        for i in infos]}  # fmt: skip


@router.post("/webhook-credentials/{credential_id}/rotate")
async def rotate_cred(
    credential_id: str, request: Request, tenant_id: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    rt = runtime(request)
    _check_owner(credential_id, tenant_id)
    created = await rotate_credential(
        rt.store.db, rt.vault, rt.clock, rt.ids, tenant_id, credential_id, actor="api"
    )
    return {"credential_id": created.credential_id, "secret": created.secret, "mode": created.mode}


@router.delete("/webhook-credentials/{credential_id}", status_code=204)
async def revoke_cred(
    credential_id: str, request: Request, tenant_id: uuid.UUID = Depends(tenant_id_dep)
) -> None:
    rt = runtime(request)
    _check_owner(credential_id, tenant_id)
    await revoke_credential(
        rt.store.db, rt.vault, rt.clock, rt.ids, tenant_id, credential_id, actor="api"
    )


def _check_owner(credential_id: str, tenant_id: uuid.UUID) -> None:
    try:
        mine = tenant_of_credential(credential_id) == tenant_id
    except WebhookAuthError:
        mine = False
    if not mine:  # another tenant's (or a malformed) id looks exactly like a missing one
        raise CredentialNotFoundError("no such credential", missing_input=credential_id)
