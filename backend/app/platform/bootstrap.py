"""First-run bootstrap for the self-hosted edition (FR-M11-12): one default tenant, paper mode."""

from __future__ import annotations

import uuid

from sqlalchemy import select

from app.core.interfaces import Clock
from app.platform.db.models import Tenant
from app.platform.db.session import Database

_NS = uuid.UUID("6f1f0c2e-5b0a-4d6e-9d5e-7a1c3b2e8f10")


def default_tenant_id(name: str = "default") -> uuid.UUID:
    """Deterministic id so the tenant can be located under RLS before it is readable."""
    return uuid.uuid5(_NS, f"tenant:{name}")


async def ensure_default_tenant(db: Database, clock: Clock, name: str = "default") -> uuid.UUID:
    tid = default_tenant_id(name)
    async with db.session(tid) as s:
        existing = (await s.execute(select(Tenant).where(Tenant.id == tid))).scalar_one_or_none()
        if existing is None:
            s.add(Tenant(id=tid, name=name, status="active", created_at=clock.now()))
    return tid
