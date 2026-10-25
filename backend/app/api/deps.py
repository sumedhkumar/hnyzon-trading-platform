from __future__ import annotations

import uuid
from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import TenantContextError
from app.platform.bootstrap import default_tenant_id


def tenant_id_dep(request: Request) -> uuid.UUID:
    """The signed-in principal's tenant; with no login configured (development) the default tenant, never another."""
    settings = request.app.state.settings
    principal = getattr(request.state, "principal", None)
    if principal is not None and settings.auth_mode != "none":
        return principal.tenant_id  # type: ignore[no-any-return]
    if settings.single_tenant:
        return default_tenant_id(settings.default_tenant_name)
    raise TenantContextError(
        "sign in to continue (no tenant could be determined for this request)",
        missing_input="auth",
    )


async def session_dep(request: Request) -> AsyncIterator[AsyncSession]:
    tenant = tenant_id_dep(request)
    async with request.app.state.db.session(tenant) as s:
        yield s
