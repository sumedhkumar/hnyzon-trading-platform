"""Who may call what (FR-M11-01, FR-M11-03).

``POLICY`` declares, for every (method, path template) in the OpenAPI document, the permission it needs or ``PUBLIC``. ``authorize`` is
installed once as an application-wide dependency, so a route added without an entry is refused (fail closed) and
``test_api_security.py`` fails until it is classified. Handlers that act on more than the route permission says (promoting a strategy
to live, linking a live broker) call ``require`` themselves.

CSRF: sessions are ``HttpOnly; SameSite=Strict`` cookies, every mutating route takes a JSON body, there is no CORS, and a cookie-borne
request whose ``Origin`` names another host is refused.
"""

from __future__ import annotations

import re
from typing import Final

from fastapi import Request, WebSocket
from starlette.requests import HTTPConnection

from app.platform.auth import (
    AuthError,
    ForbiddenError,
    Permission,
    Principal,
    check_permission,
)

P = Permission


class _Public:
    """Marker: needs no login (health, signed links, the login endpoints themselves)."""


PUBLIC: Final = _Public()

POLICY: dict[tuple[str, str], Permission | _Public] = {
    # ---- open: probes, signed one-time links, signed webhooks, login ----
    ("GET", "/health"): PUBLIC, ("GET", "/api/v1/status"): PUBLIC, ("GET", "/ready"): PUBLIC, ("GET", "/metrics"): PUBLIC,
    ("GET", "/api/v1/approvals/{token}"): PUBLIC, ("POST", "/api/v1/approvals/{token}"): PUBLIC,
    ("POST", "/api/v1/webhooks/{credential_id}"): PUBLIC,
    ("POST", "/api/v1/billing/webhooks/{provider}"): PUBLIC,
    ("GET", "/api/v1/auth/status"): PUBLIC, ("POST", "/api/v1/auth/login"): PUBLIC,
    ("POST", "/api/v1/auth/setup"): PUBLIC, ("POST", "/api/v1/auth/logout"): PUBLIC,
    # ---- read-only views ----
    ("GET", "/api/v1/meta"): P.READ, ("GET", "/api/v1/tenant"): P.READ, ("GET", "/api/v1/overview"): P.READ,
    ("GET", "/api/v1/services"): P.READ, ("GET", "/api/v1/jobs"): P.READ,
    ("GET", "/api/v1/events"): P.READ, ("GET", "/api/v1/chart/{instrument}/{timeframe}"): P.READ,
    ("GET", "/api/v1/news"): P.READ, ("GET", "/api/v1/news/calendar"): P.READ, ("GET", "/api/v1/news/critical"): P.READ,
    ("GET", "/api/v1/decisions"): P.READ, ("GET", "/api/v1/decisions/{decision_id}"): P.READ,
    ("GET", "/api/v1/decisions/{decision_id}/replay"): P.READ,
    ("GET", "/api/v1/positions"): P.READ, ("GET", "/api/v1/orders"): P.READ, ("GET", "/api/v1/reconciliation"): P.READ,
    ("GET", "/api/v1/kill-switch"): P.READ, ("GET", "/api/v1/triggers"): P.READ, ("GET", "/api/v1/triggers/stream"): P.READ,
    ("GET", "/api/v1/triggers/{trigger_id}"): P.READ,
    ("GET", "/api/v1/strategies"): P.READ, ("GET", "/api/v1/strategies/{strategy_id}"): P.READ,
    ("GET", "/api/v1/skills"): P.READ, ("GET", "/api/v1/skills/{slug}"): P.READ, ("GET", "/api/v1/skills/proposals"): P.READ,
    ("GET", "/api/v1/rules"): P.READ, ("GET", "/api/v1/reviews"): P.READ,
    ("GET", "/api/v1/backtests"): P.READ, ("GET", "/api/v1/backtests/{run_id}"): P.READ, ("GET", "/api/v1/backtests/caveats"): P.READ,
    ("GET", "/api/v1/analytics/ab"): P.READ, ("GET", "/api/v1/analytics/calibration"): P.READ, ("GET", "/api/v1/analytics/caveats"): P.READ,
    ("GET", "/api/v1/analytics/costs"): P.READ, ("GET", "/api/v1/analytics/equity"): P.READ, ("GET", "/api/v1/analytics/journal-health"): P.READ,
    ("GET", "/api/v1/analytics/metrics"): P.READ, ("GET", "/api/v1/analytics/kpis"): P.READ,
    ("GET", "/api/v1/settings/limits"): P.READ, ("GET", "/api/v1/settings/brokers"): P.READ, ("GET", "/api/v1/settings/notifications"): P.READ,
    ("GET", "/api/v1/settings/secrets"): P.READ, ("GET", "/api/v1/setup/status"): P.READ, ("GET", "/api/v1/connectivity"): P.READ,
    ("GET", "/api/v1/auth/me"): P.READ, ("POST", "/api/v1/auth/mfa/begin"): P.READ, ("POST", "/api/v1/auth/mfa/confirm"): P.READ,
    ("GET", "/api/v1/compliance"): P.READ, ("GET", "/api/v1/onboarding"): P.READ, ("GET", "/api/v1/compliance/documents/{document}"): P.READ, ("GET", "/api/v1/usage"): P.READ,
    # ---- trading actions ----
    ("POST", "/api/v1/decisions/{decision_id}/confirm"): P.TRADE, ("POST", "/api/v1/decisions/{decision_id}/reject"): P.TRADE,
    ("POST", "/api/v1/positions/{position_id}/close"): P.TRADE, ("POST", "/api/v1/positions/{position_id}/reduce"): P.TRADE,
    ("POST", "/api/v1/positions/{position_id}/stops"): P.TRADE, ("POST", "/api/v1/reconciliation/run"): P.TRADE,
    ("POST", "/api/v1/triggers"): P.TRADE, ("POST", "/api/v1/jobs/{name}/run"): P.TRADE, ("POST", "/api/v1/reviews/run"): P.TRADE,
    ("POST", "/api/v1/kill-switch/engage"): P.KILL_SWITCH_ENGAGE, ("POST", "/api/v1/kill-switch/release"): P.KILL_SWITCH_RELEASE,
    # ---- configuration ----
    ("POST", "/api/v1/strategies"): P.STRATEGY_WRITE, ("PATCH", "/api/v1/strategies/{strategy_id}"): P.STRATEGY_WRITE,
    ("POST", "/api/v1/strategies/{strategy_id}/auto-mode"): P.STRATEGY_WRITE, ("POST", "/api/v1/strategies/{strategy_id}/state"): P.STRATEGY_WRITE,
    ("POST", "/api/v1/strategies/{strategy_id}/skills"): P.STRATEGY_WRITE, ("DELETE", "/api/v1/strategies/{strategy_id}/skills/{slug}"): P.STRATEGY_WRITE,
    ("POST", "/api/v1/rules"): P.STRATEGY_WRITE,
    ("POST", "/api/v1/rules/build"): P.RESEARCH_RUN, ("POST", "/api/v1/rules/check"): P.RESEARCH_RUN, ("POST", "/api/v1/rules/test"): P.RESEARCH_RUN,
    ("POST", "/api/v1/backtests"): P.RESEARCH_RUN,
    ("POST", "/api/v1/skills"): P.SKILLS_WRITE, ("POST", "/api/v1/skills/lint"): P.SKILLS_WRITE, ("POST", "/api/v1/skills/seed-library"): P.SKILLS_WRITE,
    ("POST", "/api/v1/skills/{slug}/rollback"): P.SKILLS_WRITE, ("POST", "/api/v1/skills/{slug}/test"): P.SKILLS_WRITE,
    ("POST", "/api/v1/skills/{slug}/versions"): P.SKILLS_WRITE,
    ("POST", "/api/v1/skills/proposals/{proposal_id}/approve"): P.SKILLS_WRITE, ("POST", "/api/v1/skills/proposals/{proposal_id}/reject"): P.SKILLS_WRITE,
    ("PUT", "/api/v1/settings/limits"): P.LIMITS_WRITE,
    ("POST", "/api/v1/setup/tradingview/connect"): P.BROKERS_WRITE, ("POST", "/api/v1/setup/tradingview/skip"): P.BROKERS_WRITE,
    ("DELETE", "/api/v1/setup/tradingview"): P.BROKERS_WRITE, ("POST", "/api/v1/setup/start"): P.LIMITS_WRITE,
    ("POST", "/api/v1/settings/brokers"): P.BROKERS_WRITE, ("DELETE", "/api/v1/settings/brokers/{key}"): P.BROKERS_WRITE,
    ("PUT", "/api/v1/settings/secrets/{name}"): P.SECRETS_WRITE, ("DELETE", "/api/v1/settings/secrets/{name}"): P.SECRETS_WRITE,
    ("GET", "/api/v1/webhook-credentials"): P.SECRETS_WRITE, ("POST", "/api/v1/webhook-credentials"): P.SECRETS_WRITE,
    ("DELETE", "/api/v1/webhook-credentials/{credential_id}"): P.SECRETS_WRITE, ("POST", "/api/v1/webhook-credentials/{credential_id}/rotate"): P.SECRETS_WRITE,
    ("PUT", "/api/v1/settings/notifications/{event}"): P.NOTIFY_WRITE, ("POST", "/api/v1/settings/notifications/test"): P.NOTIFY_WRITE,
    ("POST", "/api/v1/settings/push-subscriptions"): P.NOTIFY_WRITE,
    # ---- records, compliance, privacy, administration ----
    ("GET", "/api/v1/audit"): P.AUDIT_READ, ("GET", "/api/v1/audit/verify"): P.AUDIT_READ,
    ("GET", "/api/v1/analytics/export.csv"): P.DATA_EXPORT,
    ("POST", "/api/v1/compliance/accept"): P.COMPLIANCE_ACCEPT, ("POST", "/api/v1/compliance/jurisdiction"): P.COMPLIANCE_ACCEPT,
    ("POST", "/api/v1/compliance/override"): P.ADMIN_CONSOLE,
    ("GET", "/api/v1/privacy/export"): P.DATA_EXPORT, ("POST", "/api/v1/privacy/erase"): P.DATA_ERASE,
    ("GET", "/api/v1/users"): P.USERS_MANAGE, ("POST", "/api/v1/users"): P.USERS_MANAGE,
    ("POST", "/api/v1/users/{user_id}/role"): P.USERS_MANAGE, ("DELETE", "/api/v1/users/{user_id}"): P.USERS_MANAGE,
    ("GET", "/api/v1/impersonation"): P.USERS_MANAGE, ("POST", "/api/v1/impersonation/grant"): P.USERS_MANAGE,
    ("POST", "/api/v1/impersonation/{grant_id}/revoke"): P.USERS_MANAGE,
    ("GET", "/api/v1/admin/overview"): P.ADMIN_CONSOLE, ("POST", "/api/v1/admin/impersonate"): P.ADMIN_CONSOLE,
    ("POST", "/api/v1/admin/plan"): P.ADMIN_CONSOLE,
}  # fmt: skip

_CONVERTER = re.compile(
    r"\{(\w+):\w+\}"
)  # "{name:path}" in a route is "{name}" in OpenAPI and in POLICY
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def route_template(request: HTTPConnection) -> str:
    route = request.scope.get("route")
    return _CONVERTER.sub(
        lambda m: "{" + m.group(1) + "}", str(getattr(route, "path", request.url.path))
    )


def _origin_ok(request: HTTPConnection) -> bool:
    origin, host = request.headers.get("origin"), request.headers.get("host")
    return origin is None or host is None or origin.split("://", 1)[-1] == host


async def authenticate(request: HTTPConnection) -> Principal | None:
    provider = getattr(request.app.state, "auth", None)
    if provider is None:
        return None
    principal: Principal | None = await provider.authenticate(
        {k.lower(): v for k, v in request.headers.items()}, dict(request.cookies)
    )
    return principal


async def authorize(request: HTTPConnection) -> None:
    """Application-wide dependency: resolve the principal, check the route's permission, remember the principal for the handler.

    WebSockets are authenticated by their own handler (``websocket_principal``) before the connection is accepted."""
    if request.scope["type"] != "http":
        return
    method = str(request.scope["method"])
    key = (method, route_template(request))
    needed = POLICY.get(key)
    if needed is PUBLIC:
        request.state.principal = await authenticate(
            request
        )  # optional: lets /auth/status say who is asking
        return
    if needed is None:
        raise ForbiddenError(
            "this endpoint has no declared permission, so it is closed", missing_input="policy"
        )
    principal = await authenticate(request)
    if principal is None:
        raise AuthError("sign in to continue", missing_input="login")
    if method not in SAFE_METHODS and not _origin_ok(request):
        raise ForbiddenError("cross-origin request refused")
    assert isinstance(needed, Permission)
    check_permission(principal, needed)
    request.state.principal = principal


def principal_of(request: Request) -> Principal | None:
    return getattr(request.state, "principal", None)


def require(request: Request, permission: Permission) -> Principal:
    """For handlers whose required permission depends on the request body (going live, linking a live account)."""
    principal = principal_of(request)
    if principal is None:
        raise AuthError("sign in to continue", missing_input="login")
    check_permission(principal, permission)
    return principal


async def websocket_principal(websocket: WebSocket) -> Principal | None:
    provider = getattr(websocket.app.state, "auth", None)
    if provider is None:
        return None
    principal: Principal | None = await provider.authenticate(
        {k.lower(): v for k, v in websocket.headers.items()}, dict(websocket.cookies)
    )
    if principal is not None and not principal.can(Permission.READ):
        return None
    return principal
