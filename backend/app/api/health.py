from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from app.api.metrics import CONTENT_TYPE

router = APIRouter()


@router.get("/health")
async def health() -> dict[str, str]:
    """Liveness only: the process is up. Dependencies are reported by /ready."""
    return {"status": "ok"}


async def _check(name: str, coro: Any) -> tuple[str, dict[str, Any]]:
    try:
        await asyncio.wait_for(coro, timeout=2.0)
        return name, {"ok": True}
    except Exception as exc:  # report the class only: messages may contain DSNs
        return name, {"ok": False, "reason": type(exc).__name__}


@router.get("/ready")
async def ready(request: Request) -> JSONResponse:
    state = request.app.state
    checks = [_check("database", state.db.ping())]
    if state.redis is not None:
        checks.append(_check("redis", state.redis.ping()))
    results = dict(await asyncio.gather(*checks))
    degraded = [n for n, r in results.items() if not r["ok"]]
    body = {
        "status": "ready" if not degraded else "degraded",
        "checks": results,
        "degraded": degraded,
    }
    return JSONResponse(body, status_code=200 if not degraded else 503)


@router.get("/metrics")
async def metrics(request: Request) -> Response:
    stack = getattr(request.app.state, "stack", None)
    if (
        stack is not None
    ):  # scrape-time gauges come from the database, so they cannot drift from the UI
        await stack.ops.refresh(
            stack.db,
            stack.clock,
            await stack.tenants(),
            usage=stack.usage,
            kill_switch=stack.kill_switch,
        )
    return Response(request.app.state.metrics.render(), media_type=CONTENT_TYPE)
