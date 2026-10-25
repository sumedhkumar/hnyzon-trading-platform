from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import session_dep, tenant_id_dep
from app.platform.compliance import DISCLAIMER
from app.platform.db.models import Tenant

router = APIRouter(prefix="/api/v1", tags=["v1"])

API_VERSION = "0.1.0"


@router.get("/meta")
async def meta(request: Request, _tenant: uuid.UUID = Depends(tenant_id_dep)) -> dict[str, object]:
    """Drives the PAPER/DEMO/LIVE badge shown on every screen (FR-M10-07)."""
    s = request.app.state.settings
    return {
        "version": API_VERSION,
        "environment": s.environment.value,
        "live_execution_enabled": s.live_execution_enabled,
        "single_tenant": s.single_tenant,
        "auth_mode": s.auth_mode,
        "disclaimer": DISCLAIMER,
    }


@router.get("/tenant")
async def current_tenant(session: AsyncSession = Depends(session_dep)) -> dict[str, str]:
    """The tenant this request is scoped to (proves the scoped-session dependency end to end)."""
    row = (await session.execute(select(Tenant.id, Tenant.name))).one()
    return {"id": str(row.id), "name": row.name}
