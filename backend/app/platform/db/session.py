"""Async engine + tenant-scoped sessions (FR-M11-02).

Defence in depth:
1. Postgres: ``set_config('app.tenant_id', ..., true)`` (== SET LOCAL) per transaction, enforced by
   RLS policies created in the initial migration. The app must connect as a non-owner role
   without BYPASSRLS.
2. Every backend: an ORM guard injects ``tenant_id == <session tenant>`` into every SELECT /
   UPDATE / DELETE on tenant tables and rejects writes for another tenant.
Sessions without tenant context (``tenant_id=None`` in a scoped session) fail closed.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria
from sqlalchemy.pool import StaticPool

from app.core.errors import TenantContextError
from app.platform.db.models import TENANT_EXEMPT, Base, Tenant


def _tenant_models() -> list[type[Any]]:
    return [
        m.class_
        for m in Base.registry.mappers
        if m.class_.__tablename__ not in TENANT_EXEMPT and hasattr(m.class_, "tenant_id")
    ]


_TENANT_MODELS = _tenant_models()


def _current_tenant(state_info: dict[str, Any]) -> uuid.UUID | None:
    if not state_info.get("scoped"):
        return None  # unscoped admin/bootstrap session
    tid = state_info.get("tenant_id")
    if tid is None:
        raise TenantContextError("tenant context missing (fail closed)", missing_input="tenant_id")
    return uuid.UUID(str(tid))


@event.listens_for(Session, "do_orm_execute")
def _inject_tenant_criteria(state: ORMExecuteState) -> None:
    tid = _current_tenant(state.session.info)
    if tid is None or not (state.is_select or state.is_update or state.is_delete):
        return
    stmt = state.statement
    # NOTE: plain SQL expressions, NOT lambdas. lambda criteria are cached by code object and a
    # cached closure value once leaked the first tenant's id into later queries.
    for model in _TENANT_MODELS:
        stmt = stmt.options(
            with_loader_criteria(model, model.tenant_id == tid, include_aliases=True)
        )
    stmt = stmt.options(with_loader_criteria(Tenant, Tenant.id == tid, include_aliases=True))
    state.statement = stmt


@event.listens_for(Session, "before_flush")
def _guard_writes(session: Session, *_: Any) -> None:
    tid = _current_tenant(session.info)
    if tid is None:
        return
    for obj in list(session.new) + list(session.dirty):
        if isinstance(obj, Tenant):
            if obj.id != tid:
                raise TenantContextError("cross-tenant write refused")
        elif hasattr(obj, "tenant_id") and obj.tenant_id != tid:
            raise TenantContextError("cross-tenant write refused")
    for obj in session.deleted:
        if hasattr(obj, "tenant_id") and obj.tenant_id != tid:
            raise TenantContextError("cross-tenant delete refused")


class Database:
    def __init__(
        self,
        url: str,
        *,
        echo: bool = False,
        pool_size: int = 10,
        max_overflow: int = 20,
        pool_timeout: float = 30.0,
    ) -> None:
        self.url = url
        self.is_sqlite = url.startswith("sqlite")
        kwargs: dict[str, Any] = {"echo": echo}
        if self.is_sqlite and ":memory:" in url:
            kwargs.update(poolclass=StaticPool, connect_args={"check_same_thread": False})
        else:
            kwargs.update(pool_size=pool_size, max_overflow=max_overflow, pool_timeout=pool_timeout)
            if not self.is_sqlite:
                kwargs.update(pool_pre_ping=True)
        self.engine: AsyncEngine = create_async_engine(url, **kwargs)
        if self.is_sqlite:

            @event.listens_for(self.engine.sync_engine, "connect")
            def _pragmas(dbapi_conn: Any, _: Any) -> None:
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA foreign_keys=ON")
                cur.execute("PRAGMA busy_timeout=5000")
                if ":memory:" not in url:
                    cur.execute("PRAGMA journal_mode=WAL")
                cur.close()

        self._maker = async_sessionmaker(self.engine, expire_on_commit=False)

    @asynccontextmanager
    async def session(self, tenant_id: uuid.UUID | None) -> AsyncIterator[AsyncSession]:
        """Tenant-scoped transaction. ``tenant_id=None`` => every query fails closed."""
        async with self._maker() as s, s.begin():
            s.info["scoped"] = True
            s.info["tenant_id"] = tenant_id
            if tenant_id is not None and not self.is_sqlite:
                await s.execute(
                    text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_id)}
                )
            yield s

    @asynccontextmanager
    async def admin_session(self) -> AsyncIterator[AsyncSession]:
        """Unscoped session for bootstrap/migrations/tests. NEVER expose to request handlers."""
        async with self._maker() as s, s.begin():
            yield s

    async def ping(self) -> None:
        async with self.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    async def dispose(self) -> None:
        await self.engine.dispose()
