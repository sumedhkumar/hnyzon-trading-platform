"""Builds the configured ``AuthProvider`` (FR-M11-01). ``none`` is only reachable in PAPER/DEMO single-tenant setups (see ``Settings``)."""

from __future__ import annotations

import uuid
from typing import Any

from app.core.config import Settings
from app.core.interfaces import Clock, IdGenerator
from app.platform.auth import AuthProvider, JwtAuth, LocalAuth, NoAuth
from app.platform.bootstrap import default_tenant_id
from app.platform.db.session import Database


def build_auth(
    settings: Settings, db: Database, clock: Clock, ids: IdGenerator
) -> tuple[AuthProvider, LocalAuth | None]:
    default = default_tenant_id(settings.default_tenant_name)
    if settings.auth_mode == "local":
        local = LocalAuth(db, clock, ids, default, secure_cookie=settings.cookie_secure)
        return local, local
    if settings.auth_mode == "jwt":
        assert settings.jwt_issuer and settings.jwt_audience and settings.jwt_jwks_url

        async def resolve(_claims: dict[str, Any]) -> uuid.UUID | None:
            return default if settings.single_tenant else None

        return (
            JwtAuth(
                issuer=settings.jwt_issuer,
                audience=settings.jwt_audience,
                jwks_url=settings.jwt_jwks_url,
                clock=clock,
                resolve_tenant=resolve,
            ),
            None,
        )
    return NoAuth(default), None
