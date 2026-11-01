"""First-run setup: connect MT5 and TradingView, then start with sensible defaults (the "ideal conditions" start).

Nothing here weakens a safety gate: LIVE stays off, the system risk cap still applies, and every default is an ordinary
risk-limit / strategy record that an admin can change afterwards in Settings.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select

from app.api.common import actor_dep, stack_dep
from app.api.deps import tenant_id_dep
from app.api.strategies import StrategyCreate, create_strategy
from app.composition import Stack
from app.core.enums import StrategyState, Venue
from app.data.tradingview import find_bridge_dir, node_command
from app.platform import audit, tradingview_setup
from app.platform.db.models import Strategy
from app.risk.limits import RiskLimits

router = APIRouter(prefix="/api/v1", tags=["setup"])
SKIPPED = "setup:tradingview_skipped"
STARTER = ("Starter - EURUSD M15", "EURUSD", "M15")


async def _flag(stack: Stack, name: str) -> bool:
    try:
        await stack.vault.get_secret(name)
    except Exception:
        return False
    return True


def _mt5_handle(stack: Stack) -> Any:
    return next((h for h in stack.brokers.all() if h.venue is Venue.MT5), None)


async def _status(stack: Stack, tenant: uuid.UUID) -> dict[str, Any]:
    handle = _mt5_handle(stack)
    mt5: dict[str, Any] = {"linked": handle is not None}
    if handle is not None:
        try:
            health = await handle.broker.healthcheck()
            ok, detail = health.ok, health.detail or ""
        except Exception as exc:
            ok, detail = False, f"unreachable ({type(exc).__name__})"
        mt5 |= {
            "key": handle.key,
            "account_ref": handle.account_ref,
            "environment": handle.environment.value,
            "connected": ok,
            "detail": detail,
        }
    bridge_dir = find_bridge_dir(stack.settings.tradingview_bridge_dir, tradingview_setup.REPO_ROOT)
    tradingview = {
        "connected": stack.chart.connected,
        "chart": stack.chart.connected_to,
        "skipped": await _flag(stack, SKIPPED),
        "bridge_found": bridge_dir is not None,
        "node_found": node_command() is not None,
    }
    async with stack.db.session(tenant) as s:
        strategies = int((await s.execute(select(func.count()).select_from(Strategy))).scalar_one())
    started = await stack.limits.has_record(tenant) and strategies > 0
    ready = bool(mt5["linked"]) and (tradingview["connected"] or tradingview["skipped"]) and started
    return {
        "mt5": mt5,
        "tradingview": tradingview,
        "started": started,
        "ready": ready,
        "wizard": stack.settings.setup_wizard_enabled and not ready,
    }


@router.get("/setup/status")
async def setup_status(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    return await _status(stack, tenant)


_probe_cache: dict[int, tuple[float, dict[str, Any]]] = {}
PROBE_SECONDS = 5.0


async def _probe_tradingview(stack: Stack) -> dict[str, Any]:
    """Ask the bridge whether TradingView Desktop is really reachable (cached, so header polling stays cheap)."""
    now = time.monotonic()
    hit = _probe_cache.get(id(stack))
    if hit and now - hit[0] < PROBE_SECONDS:
        return hit[1]
    client = stack.chart.client
    if client is None:
        out: dict[str, Any] = {"reachable": False, "detail": "not connected"}
    else:
        try:
            result = await asyncio.wait_for(client.call_tool("tv_health_check", {}), timeout=4.0)
            data = result.data if isinstance(result.data, dict) else {}
            if result.is_error or not data.get("cdp_connected"):
                out = {
                    "reachable": False,
                    "detail": "TradingView Desktop is not reachable on its debug port",
                }
            else:
                out = {
                    "reachable": True,
                    "symbol": data.get("chart_symbol"),
                    "timeframe": data.get("chart_resolution"),
                    "detail": "",
                }
        except Exception as exc:
            out = {"reachable": False, "detail": f"bridge unreachable ({type(exc).__name__})"}
    _probe_cache[id(stack)] = (now, out)
    return out


@router.get("/connectivity")
async def connectivity(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    """One small read for the header badge: TradingView, MT5 and which source feeds the charts."""
    status = await _status(stack, tenant)
    tv = status["tradingview"]
    probe = await _probe_tradingview(stack) if tv["connected"] else {}
    if tv["connected"]:
        state = "connected" if probe.get("reachable") else "disconnected"
    else:
        state = "skipped" if tv["skipped"] else "disconnected"
    detail = probe.get("detail") or ("" if state == "connected" else "TradingView is not connected")
    provider = stack.settings.data_provider
    return {
        "tradingview": {
            "state": state,
            "chart": {"symbol": probe.get("symbol"), "timeframe": probe.get("timeframe")}
            if state == "connected"
            else None,
            "detail": detail,
        },
        "mt5": {
            "linked": status["mt5"]["linked"],
            "connected": bool(status["mt5"].get("connected")),
            "detail": status["mt5"].get("detail", ""),
        },
        "data_feed": {"provider": provider, "live": provider in ("mt5", "tradingview")},
    }


@router.post("/setup/tradingview/connect")
async def connect_tradingview(
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    try:
        info = await tradingview_setup.connect(
            stack.chart, stack.clock, stack.vault, stack.settings.tradingview_bridge_dir
        )
    except tradingview_setup.TradingViewUnavailable as exc:
        raise HTTPException(status_code=422, detail=exc.message) from None
    with contextlib.suppress(Exception):
        await stack.vault.revoke(SKIPPED)
    await audit.append(
        stack.db,
        tenant,
        stack.clock,
        stack.ids,
        actor=actor,
        action="setup.tradingview",
        target="tradingview",
        after={"connected": True},
    )
    return {**info, **await _status(stack, tenant)}


@router.post("/setup/tradingview/skip")
async def skip_tradingview(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    await stack.vault.put_secret(SKIPPED, "1")
    return await _status(stack, tenant)


@router.delete("/setup/tradingview")
async def disconnect_tradingview(
    stack: Stack = Depends(stack_dep), tenant: uuid.UUID = Depends(tenant_id_dep)
) -> dict[str, Any]:
    await tradingview_setup.disconnect(stack.chart, stack.vault)
    return await _status(stack, tenant)


@router.post("/setup/start")
async def start(
    stack: Stack = Depends(stack_dep),
    tenant: uuid.UUID = Depends(tenant_id_dep),
    actor: str = Depends(actor_dep),
) -> dict[str, Any]:
    """Apply the default risk limits and a starter strategy (only where none exist yet), routed to the linked MT5 account."""
    handle = _mt5_handle(stack)
    if handle is None:
        raise HTTPException(status_code=409, detail="link your MetaTrader 5 account first")
    if not await stack.limits.has_record(tenant):
        tradable = tuple(
            c for c in stack.master.canonical_symbols() if Venue.MT5 in stack.master.venues_for(c)
        )
        await stack.limits.initialise(tenant, RiskLimits(allowed_instruments=tradable), actor=actor)
    async with stack.db.session(tenant) as s:
        existing = (await s.execute(select(Strategy.id).limit(1))).scalar_one_or_none()
    if existing is None:
        name, instrument, timeframe = STARTER
        created = await create_strategy(
            StrategyCreate(
                name=name, instrument=instrument, timeframe=timeframe, broker_key=handle.key
            ),
            stack,
            tenant,
            actor,
        )
        await stack.lifecycle.transition(
            tenant, uuid.UUID(str(created["id"])), StrategyState.PAPER, actor=actor
        )
    await audit.append(
        stack.db,
        tenant,
        stack.clock,
        stack.ids,
        actor=actor,
        action="setup.start",
        target=handle.key,
        after={"defaults": True},
    )
    return await _status(stack, tenant)
