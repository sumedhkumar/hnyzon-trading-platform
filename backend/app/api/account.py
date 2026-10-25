"""Sign-in, MFA, users and consented support access (FR-M11-01, FR-M11-03, FR-M11-10).

Three auth modes (``HNYZON_AUTH_MODE``): ``none`` (development and the demo: everyone is the owner), ``local`` (e-mail + password + TOTP,
revocable server-side sessions) and ``jwt`` (a managed identity provider issues the tokens; sign-in happens there, so the login and
user-management endpoints answer 404). Which routes need which permission is declared in ``app.api.security``.
"""

from __future__ import annotations

import hmac
import secrets
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import Field

from app.api.common import Body, stack_dep
from app.api.security import principal_of, require
from app.composition import Stack
from app.platform.auth import (
    SESSION_COOKIE,
    SESSION_TTL,
    AuthError,
    LocalAuth,
    Permission,
    Principal,
    Role,
)
from app.platform.impersonation import ImpersonationService

router = APIRouter(prefix="/api/v1", tags=["account"])


def local_auth(request: Request) -> LocalAuth:
    auth: LocalAuth | None = getattr(request.app.state, "local_auth", None)
    if auth is None:
        raise HTTPException(
            status_code=404,
            detail="accounts are managed by the identity provider in this deployment",
        )
    return auth


def _imp(stack: Stack) -> ImpersonationService:
    if stack.impersonation is None:
        raise HTTPException(
            status_code=404, detail="support access is only available with local accounts"
        )
    return stack.impersonation


def _user_json(principal: Principal, mfa_enabled: bool) -> dict[str, Any]:
    return {
        "id": str(principal.user_id),
        "email": principal.email,
        "role": principal.role.value,
        "mfa_enabled": mfa_enabled,
        "mfa_verified": principal.mfa_verified,
        "support_session": principal.impersonated_by is not None,
        "permissions": sorted(p.value for p in Permission if principal.can(p)),
    }


def _set_cookie(request: Request, response: Response, token: str) -> None:
    secure = bool(request.app.state.settings.cookie_secure) or request.url.scheme == "https"
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=int(SESSION_TTL.total_seconds()),
        httponly=True,
        samesite="strict",
        secure=secure,
        path="/",
    )


@router.get("/auth/status")
async def auth_status(request: Request) -> dict[str, Any]:
    """Tells the login screen what to show; reveals nothing about accounts beyond whether the first one exists."""
    settings = request.app.state.settings
    local: LocalAuth | None = getattr(request.app.state, "local_auth", None)
    principal = principal_of(request)
    mfa = bool(local and principal and await local.mfa_enabled(principal.user_id))
    return {
        "mode": settings.auth_mode,
        "setup_required": bool(local and await local.user_count() == 0),
        "authenticated": principal is not None,
        "user": _user_json(principal, mfa) if principal else None,
        "environment": settings.environment.value,
    }


class SetupBody(Body):
    email: str = Field(max_length=320)
    password: str = Field(min_length=12, max_length=200)
    setup_code: str = Field(max_length=200)


@router.post("/auth/setup")
async def setup(body: SetupBody, request: Request, response: Response) -> dict[str, Any]:
    """Create the first (owner) account. Needs the one-time setup code printed in the server log or set as HNYZON_SETUP_TOKEN."""
    auth = local_auth(request)
    await _throttle(request, "setup")
    expected: str = request.app.state.setup_token
    if await auth.user_count() > 0:
        raise HTTPException(status_code=409, detail="an owner account already exists")
    if not hmac.compare_digest(body.setup_code.encode(), expected.encode()):
        raise AuthError("the setup code is not correct")
    await auth.create_user(body.email, body.password, Role.OWNER)
    token, principal = await auth.login(body.email, body.password, ip=_ip(request))
    _set_cookie(request, response, token)
    return {"user": _user_json(principal, False)}


class LoginBody(Body):
    email: str = Field(max_length=320)
    password: str = Field(max_length=200)
    code: str | None = Field(default=None, max_length=8)


def _ip(request: Request) -> str:
    return request.client.host if request.client else ""


async def _throttle(request: Request, scope: str) -> None:
    """Credential-guessing brake by client address (the per-account lock-out covers one account; this covers many)."""
    stack: Stack | None = getattr(request.app.state, "stack", None)
    if stack is None:
        return
    decision = await stack.runtime.limiter.check(
        scope, _ip(request) or "unknown", request.app.state.settings.login_rate_limit_per_minute
    )
    if not decision.allowed:
        raise HTTPException(
            status_code=429,
            detail=decision.reason or "too many attempts",
            headers={"Retry-After": str(decision.retry_after)},
        )


@router.post("/auth/login")
async def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
    auth = local_auth(request)
    await _throttle(request, "login")
    token, principal = await auth.login(body.email, body.password, body.code, ip=_ip(request))
    _set_cookie(request, response, token)
    return {"user": _user_json(principal, principal.mfa_verified)}


class Empty(Body):
    pass


@router.post("/auth/logout")
async def logout(_body: Empty, request: Request, response: Response) -> dict[str, bool]:
    auth: LocalAuth | None = getattr(request.app.state, "local_auth", None)
    token = request.cookies.get(SESSION_COOKIE)
    if auth is not None and token:
        await auth.logout(token)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@router.get("/auth/me")
async def me(request: Request) -> dict[str, Any]:
    principal = require(request, Permission.READ)
    local: LocalAuth | None = getattr(request.app.state, "local_auth", None)
    return _user_json(principal, bool(local and await local.mfa_enabled(principal.user_id)))


@router.post("/auth/mfa/begin")
async def mfa_begin(_body: Empty, request: Request) -> dict[str, str]:
    """Start enrolling an authenticator app. The secret is shown once; MFA is not active until a code from the app is confirmed."""
    principal = require(request, Permission.READ)
    secret, uri = await local_auth(request).begin_mfa(principal.user_id)
    return {"secret": secret, "otpauth_uri": uri}


class CodeBody(Body):
    code: str = Field(min_length=6, max_length=6)


@router.post("/auth/mfa/confirm")
async def mfa_confirm(body: CodeBody, request: Request) -> dict[str, bool]:
    principal = require(request, Permission.READ)
    if not await local_auth(request).confirm_mfa(
        principal.user_id, body.code, principal.session_id
    ):
        raise AuthError("that code is not correct; check the clock on your phone")
    return {"mfa_enabled": True}


# ---- users ---------------------------------------------------------------------------------------------------------------------------
@router.get("/users")
async def users(request: Request) -> dict[str, Any]:
    return {"items": await local_auth(request).list_users(), "roles": [r.value for r in Role]}


class NewUser(Body):
    email: str = Field(max_length=320)
    password: str = Field(min_length=12, max_length=200)
    role: Role = Role.VIEWER


@router.post("/users")
async def add_user(body: NewUser, request: Request) -> dict[str, str]:
    principal = require(request, Permission.USERS_MANAGE)
    user_id = await local_auth(request).create_user(body.email, body.password, body.role)
    return {"id": str(user_id), "created_by": principal.actor}


class RoleBody(Body):
    role: Role


@router.post("/users/{user_id}/role")
async def change_role(user_id: uuid.UUID, body: RoleBody, request: Request) -> dict[str, str]:
    principal = require(request, Permission.USERS_MANAGE)
    if user_id == principal.user_id:
        raise HTTPException(status_code=409, detail="you cannot change your own role")
    await local_auth(request).set_role(user_id, body.role, actor=principal.actor)
    return {"role": body.role.value}


@router.delete("/users/{user_id}")
async def remove_user(user_id: uuid.UUID, request: Request) -> dict[str, bool]:
    principal = require(request, Permission.USERS_MANAGE)
    if user_id == principal.user_id:
        raise HTTPException(status_code=409, detail="you cannot remove your own account here")
    await local_auth(request).delete_user(user_id, actor=principal.actor)
    return {"ok": True}


# ---- consented support access ------------------------------------------------------------------------------------------------------------
class GrantBody(Body):
    operator_id: uuid.UUID
    reason: str = Field(min_length=5, max_length=300)
    minutes: int = Field(default=60, ge=5, le=240)


@router.get("/impersonation")
async def grants(request: Request, stack: Stack = Depends(stack_dep)) -> dict[str, Any]:
    principal = require(request, Permission.USERS_MANAGE)
    return {"items": await _imp(stack).list(principal.tenant_id)}


@router.post("/impersonation/grant")
async def grant_access(
    body: GrantBody, request: Request, stack: Stack = Depends(stack_dep)
) -> dict[str, str]:
    principal = require(request, Permission.USERS_MANAGE)
    grant_id = await _imp(stack).grant(principal, body.operator_id, body.reason, body.minutes)
    return {"id": str(grant_id)}


@router.post("/impersonation/{grant_id}/revoke")
async def revoke_access(
    grant_id: uuid.UUID, _body: Empty, request: Request, stack: Stack = Depends(stack_dep)
) -> dict[str, bool]:
    principal = require(request, Permission.USERS_MANAGE)
    await _imp(stack).revoke(principal, grant_id)
    return {"ok": True}


class ImpersonateBody(Body):
    grant_id: uuid.UUID


@router.post("/admin/impersonate")
async def impersonate(
    body: ImpersonateBody, request: Request, response: Response, stack: Stack = Depends(stack_dep)
) -> dict[str, Any]:
    principal = require(request, Permission.ADMIN_CONSOLE)
    token = await _imp(stack).start(principal, principal.tenant_id, body.grant_id)
    _set_cookie(request, response, token)
    return {"read_only": True}


def new_setup_token() -> str:
    return secrets.token_urlsafe(16)
