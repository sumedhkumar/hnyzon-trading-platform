"""Live views (FR-M10-05): SSE for what is happening, WebSocket + REST chart frames, and the one-time approval pages (FR-M12-03).

State is polled by the UI, agent progress arrives over SSE (``/api/v1/events``), chart frames over a WebSocket with a plain REST
fallback. Approval links open a confirmation page (GET changes nothing) and only the POST from that page acts.
"""

from __future__ import annotations

import asyncio
import html
import uuid
from datetime import datetime, timedelta
from typing import Any

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import HTMLResponse, StreamingResponse
from sqlalchemy import select

from app.api import decisions as decisions_api
from app.api.common import actor_dep, money, stack_dep, stamp
from app.api.deps import tenant_id_dep
from app.api.security import websocket_principal
from app.api.sse import sse_response
from app.composition import Stack
from app.core.enums import Venue
from app.core.errors import UnknownInstrumentError
from app.data.errors import DataError
from app.data.providers.base import supported_timeframes, timeframe_delta
from app.data.providers.demo import DemoProvider
from app.notifications.approvals import LinkError
from app.platform.db.models import PositionRecord, TriggerEventRow

router = APIRouter(prefix="/api/v1", tags=["live"])
CHART_BARS = 200
LIVE_SOURCES = frozenset({"mt5", "tradingview"})


@router.get("/events")
async def events(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep), kinds: str | None = None, after: int = 0, last_event_id: str | None = Header(default=None),
) -> StreamingResponse:  # fmt: skip
    """Server-sent events: ``progress`` (agent stages), ``decision``, ``order``, ``kill_switch``, ``service``, ``job``, ``notification``."""
    wanted = frozenset(k for k in (kinds or "").split(",") if k) or None
    resume = int(last_event_id) if last_event_id and last_event_id.isdigit() else after
    return sse_response(stack.hub.subscribe(tenant, after=resume, kinds=wanted), heartbeat=15.0)


async def chart_frame(
    stack: Stack,
    tenant: uuid.UUID,
    instrument: str,
    timeframe: str,
    venue: Venue,
    bars: int = CHART_BARS,
) -> dict[str, Any]:
    try:
        canonical = stack.master.normalize(instrument)
    except UnknownInstrumentError as exc:
        raise HTTPException(status_code=422, detail=exc.message) from None
    if timeframe.upper() not in supported_timeframes():
        raise HTTPException(
            status_code=422, detail=f"timeframe must be one of {list(supported_timeframes())}"
        )
    provider = stack.providers.get(venue)
    live = True
    note: str | None = None
    try:
        candles = await provider.ohlcv(canonical, timeframe.upper(), bars)
    except DataError as exc:
        if stack.settings.data_provider not in LIVE_SOURCES or venue is not Venue.MT5:
            raise HTTPException(status_code=503, detail=f"no market data: {exc.message}") from None
        # display only: the chart falls back to labelled demo candles; decisions never do
        provider = DemoProvider(stack.clock, master=stack.master, venue=Venue.MT5)
        live, note = False, exc.message[:200]
        try:
            candles = await provider.ohlcv(canonical, timeframe.upper(), bars)
        except DataError as fallback_exc:
            raise HTTPException(
                status_code=503, detail=f"no market data: {fallback_exc.message}"
            ) from None
    tick = None
    try:
        t = await provider.tick(canonical)
        tick = {"bid": money(t.bid), "ask": money(t.ask), "time": stamp(t.time)}
    except DataError:
        tick = None
    first = candles[0].time if candles else stack.clock.now() - timeframe_delta(timeframe) * bars
    markers: list[dict[str, Any]] = []
    async with stack.db.session(tenant) as s:
        for trig in (
            await s.execute(
                select(TriggerEventRow).where(
                    TriggerEventRow.instrument == canonical, TriggerEventRow.received_at >= first
                )
            )
        ).scalars():
            markers.append(
                {
                    "kind": "trigger",
                    "time": stamp(trig.bar_time or trig.received_at),
                    "direction": trig.direction,
                    "status": trig.status,
                    "id": str(trig.id),
                }
            )
        for pos in (
            await s.execute(
                select(PositionRecord).where(
                    PositionRecord.instrument == canonical, PositionRecord.opened_at >= first
                )
            )
        ).scalars():
            markers.append(
                {
                    "kind": "entry",
                    "time": stamp(pos.opened_at),
                    "price": money(pos.entry_price),
                    "direction": pos.side,
                    "id": str(pos.id),
                    "decision_id": str(pos.decision_id),
                }
            )
            if pos.closed_at and pos.close_price:
                markers.append(
                    {
                        "kind": "exit",
                        "time": stamp(pos.closed_at),
                        "price": money(pos.close_price),
                        "reason": pos.close_reason,
                        "id": str(pos.id),
                        "decision_id": str(pos.decision_id),
                    }
                )
    return {
        "source": provider.name, "live": live and provider.name not in {"fake", "demo"}, "source_note": note,
        "instrument": canonical, "timeframe": timeframe.upper(), "venue": venue.value, "as_of": stamp(stack.clock.now()), "tick": tick, "markers": sorted(markers, key=lambda m: m["time"] or ""),
        "candles": [{"time": int(c.time.timestamp()), "open": float(c.open), "high": float(c.high), "low": float(c.low), "close": float(c.close), "volume": float(c.volume)} for c in candles],
    }  # fmt: skip


@router.get("/chart/{instrument:path}/{timeframe}")
async def chart(
    instrument: str,
    timeframe: str,
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    venue: Venue = Venue.MT5,
    bars: int = Query(default=CHART_BARS, ge=10, le=500),
) -> dict[str, Any]:
    return await chart_frame(stack, tenant, instrument, timeframe, venue, bars)


@router.websocket("/ws/chart/{timeframe}")
async def chart_socket(
    websocket: WebSocket,
    timeframe: str,
    instrument: str,
    venue: Venue = Venue.MT5,
    interval: float = 5.0,
) -> None:
    """Pushes a full frame, then a fresh frame every ``interval`` seconds. Same-origin only (browsers send the Origin header)."""
    stack: Stack | None = getattr(websocket.app.state, "stack", None)
    origin, host = websocket.headers.get("origin"), websocket.headers.get("host")
    if stack is None or (
        origin is not None and host is not None and origin.split("://", 1)[-1] != host
    ):
        await websocket.close(code=1008)
        return
    principal = await websocket_principal(websocket)
    if principal is None:  # not signed in (or may not read): refuse before accepting
        await websocket.close(code=1008)
        return
    await websocket.accept()
    tenant = principal.tenant_id
    try:
        while True:
            try:
                await websocket.send_json(
                    await chart_frame(stack, tenant, instrument, timeframe, venue)
                )
            except HTTPException as exc:
                await websocket.send_json({"error": exc.detail})
            await asyncio.sleep(max(1.0, min(interval, 60.0)))
    except (WebSocketDisconnect, RuntimeError):
        return


# ---- approval links ----------------------------------------------------------------------------------------------------------------------------
def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    style = "body{font:16px system-ui;max-width:34rem;margin:3rem auto;padding:0 1rem}button{font:inherit;padding:.6rem 1.2rem;margin-right:.5rem}.err{color:#b00020}"
    return HTMLResponse(
        f"<!doctype html><html lang='en'><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'><title>{html.escape(title)}</title><style>{style}</style><body><h1>{html.escape(title)}</h1>{body}</body></html>",
        status_code=status,
    )


_GONE = {
    "expired": "This link has expired. Open the dashboard to decide.",
    "used": "This link was already used. Each link works once.",
    "malformed": "This link is not valid.",
    "forged": "This link is not valid.",
    "unknown": "This link is not valid.",
}


def _approvals(request: Request) -> Any:
    stack: Stack | None = getattr(request.app.state, "stack", None)
    if stack is None or stack.approvals is None:
        raise HTTPException(status_code=404, detail="approval links are not enabled")
    return stack


@router.get("/approvals/{token}", response_class=HTMLResponse)
async def approval_page(token: str, request: Request) -> HTMLResponse:
    """Shows what the link would do and a button. Opening it (or a chat app previewing it) changes nothing."""
    stack: Stack = _approvals(request)
    try:
        info = await stack.approvals.inspect(token)  # type: ignore[union-attr]
        detail = await decisions_api.decision_detail(info.decision_id, stack, info.tenant_id)
    except LinkError as exc:
        return _page(
            "Link not usable",
            f"<p class='err'>{html.escape(_GONE.get(exc.reason, 'This link is not valid.'))}</p>",
            410,
        )
    verb = "Approve and execute" if info.action == "approve" else "Reject"
    summary = f"<p><b>{html.escape(str(detail['instrument']))}</b> {html.escape(str(detail['direction']))} - confidence {detail['confidence']['value']}. {html.escape(str(detail['headline']))}</p>"
    blockers = detail["execute"]["reasons"] if info.action == "approve" else []
    note = (
        f"<p class='err'>This cannot be executed now: {html.escape('; '.join(blockers))}</p>"
        if blockers
        else ""
    )
    form = (
        ""
        if blockers
        else f"<form method='post'><button type='submit'>{html.escape(verb)}</button></form>"
    )
    return _page(
        f"{verb}?",
        summary
        + note
        + form
        + "<p>The risk engine and the executor re-check everything before any order is sent.</p>",
    )


@router.post("/approvals/{token}", response_class=HTMLResponse)
async def approval_act(token: str, request: Request) -> HTMLResponse:
    stack: Stack = _approvals(request)
    try:
        info = await stack.approvals.consume(token)  # type: ignore[union-attr]
    except LinkError as exc:
        return _page(
            "Link not usable",
            f"<p class='err'>{html.escape(_GONE.get(exc.reason, 'This link is not valid.'))}</p>",
            410,
        )
    actor = f"link:{info.link_id.hex[:8]}"
    try:
        if info.action == "approve":
            result = await decisions_api.confirm(stack, info.tenant_id, info.decision_id, actor)
            return _page("Executed", f"<p>{html.escape(result['message'])}</p>")
        await decisions_api.reject(
            stack, info.tenant_id, info.decision_id, actor, "rejected from a notification link"
        )
        return _page("Rejected", "<p>Nothing was sent to the broker.</p>")
    except HTTPException as exc:
        return _page("Not done", f"<p class='err'>{html.escape(str(exc.detail))}</p>", 409)


_ = (datetime, timedelta, actor_dep)
