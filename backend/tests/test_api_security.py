"""FR-M11-01/03/08/09/10 over HTTP: every route is classified, the endpoint x role matrix, sign-in + MFA, live gates, support access, privacy."""

from __future__ import annotations

import asyncio
import re
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.api.security import POLICY, PUBLIC
from app.platform.auth import (
    MFA_REQUIRED,
    ROLE_PERMISSIONS,
    Permission,
    Principal,
    Role,
    totp_code,
)
from app.platform.compliance import DOCUMENTS
from app.platform.db.models import Strategy
from app.platform.db.session import Database
from tests.stack_rig import TENANT, Rig, make_rig

SETUP = "setup-code-for-tests"  # secret-scan: allow
PASSWORD = "a long enough passphrase"  # secret-scan: allow


class HeaderAuth:
    """Test identity provider: the role (and MFA state) comes from request headers."""

    name = "test"

    async def authenticate(
        self, headers: dict[str, str], cookies: dict[str, str]
    ) -> Principal | None:
        role = headers.get("x-test-role")
        if role is None:
            return None
        return Principal(
            uuid.UUID(int=77), TENANT, "t@example.com", Role(role), headers.get("x-test-mfa") == "1"
        )


def _concrete(path: str) -> str:
    return re.sub(
        r"\{(\w+)\}", lambda m: str(uuid.uuid4()) if m.group(1).endswith("_id") else "x", path
    )


STREAMS = {("GET", "/api/v1/events"), ("GET", "/api/v1/triggers/stream")}


async def _call(
    rig: Rig, method: str, path: str, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, Any]]:
    """One request. A server-sent-events stream that is let through never ends, so "still open after a moment" means "not blocked"."""
    body = {} if method in {"POST", "PUT", "PATCH"} else None
    try:
        timeout = 1.0 if (method, path) in STREAMS else 60.0
        response = await asyncio.wait_for(
            rig.client.request(method, _concrete(path), headers=headers, json=body), timeout
        )
    except TimeoutError:
        return 200, {}
    is_json = response.headers.get("content-type", "").startswith("application/json")
    return response.status_code, (response.json().get("error", {}) if is_json else {})


def _operations(rig: Rig) -> list[tuple[str, str]]:
    schema = rig.app.openapi()
    return sorted(
        (method.upper(), path) for path, item in schema["paths"].items() for method in item
    )


async def test_every_route_is_classified_and_the_policy_names_no_ghost_routes(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        operations = set(_operations(rig))
    assert operations - set(POLICY) == set(), (
        "routes without a declared permission (they are refused at run time)"
    )
    assert set(POLICY) - operations == set(), "policy entries for routes that do not exist"


@pytest.mark.parametrize("role", [r.value for r in Role])
async def test_the_endpoint_by_role_matrix(sqlite_db: Database, tmp_path: Path, role: str) -> None:
    """Generated from the OpenAPI route table: each role is let through exactly where the policy says, never elsewhere."""
    async with make_rig(sqlite_db, tmp_path) as rig:
        rig.app.state.auth = HeaderAuth()
        wrongly_blocked: list[str] = []
        wrongly_open: list[str] = []
        for method, path in _operations(rig):
            needed = POLICY[(method, path)]
            for mfa in (False, True):
                headers = {"x-test-role": role, "x-test-mfa": "1" if mfa else "0"}
                status, error = await _call(rig, method, path, headers)
                blocked = status in (401, 403) and error.get("missing_input") in {
                    "login",
                    "policy",
                    "mfa",
                } | {f"permission:{p.value}" for p in Permission}
                if needed is PUBLIC:
                    expected_blocked = False
                else:
                    assert isinstance(needed, Permission)
                    expected_blocked = needed not in ROLE_PERMISSIONS[Role(role)] or (
                        needed in MFA_REQUIRED and not mfa
                    )
                if blocked and not expected_blocked:
                    wrongly_blocked.append(f"{role} mfa={mfa} {method} {path} -> {status} {error}")
                if expected_blocked and not blocked:
                    wrongly_open.append(f"{role} mfa={mfa} {method} {path} -> {status}")
        assert wrongly_blocked == [] and wrongly_open == []


async def test_without_a_login_only_the_public_routes_answer(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        rig.app.state.auth = HeaderAuth()
        for method, path in _operations(rig):
            status, error = await _call(rig, method, path)
            if POLICY[(method, path)] is PUBLIC:
                assert error.get("missing_input") != "login", (method, path)
            else:
                assert status == 401 and error["missing_input"] == "login", (method, path, status)


async def test_a_route_added_without_a_declared_permission_is_closed(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:

        @rig.app.get("/api/v1/surprise")
        async def surprise() -> dict[str, bool]:
            return {"open": True}

        response = await rig.client.get("/api/v1/surprise")
        assert response.status_code == 403 and response.json()["error"]["missing_input"] == "policy"


# ---- real sign-in -------------------------------------------------------------------------------------------------------------------------
def _local(sqlite_db: Database, tmp_path: Path) -> Any:
    return make_rig(sqlite_db, tmp_path, auth_mode="local", setup_token=SecretStr(SETUP))


def _other_client(rig: Rig) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rig.app, client=("203.0.113.9", 5000)),
        base_url="http://test",
    )


async def _setup_owner(rig: Rig, email: str = "owner@example.com") -> None:
    r = await rig.client.post(
        "/api/v1/auth/setup", json={"email": email, "password": PASSWORD, "setup_code": SETUP}
    )
    assert r.status_code == 200, r.text


async def _enable_mfa(rig: Rig, client: httpx.AsyncClient | None = None) -> str:
    client = client or rig.client
    begun = (await client.post("/api/v1/auth/mfa/begin", json={})).json()
    step = int(rig.clock.now().timestamp()) // 30
    r = await client.post(
        "/api/v1/auth/mfa/confirm", json={"code": totp_code(begun["secret"], step)}
    )
    assert r.status_code == 200, r.text
    return str(begun["secret"])


async def test_first_run_setup_needs_the_code_and_works_once(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with _local(sqlite_db, tmp_path) as rig:
        status = (await rig.client.get("/api/v1/auth/status")).json()
        assert (
            status["mode"] == "local"
            and status["setup_required"] is True
            and status["authenticated"] is False
        )
        assert (await rig.client.get("/api/v1/overview")).status_code == 401
        bad = await rig.client.post(
            "/api/v1/auth/setup",
            json={"email": "a@example.com", "password": PASSWORD, "setup_code": "wrong"},
        )
        assert bad.status_code == 401
        short = await rig.client.post(
            "/api/v1/auth/setup",
            json={"email": "a@example.com", "password": "short", "setup_code": SETUP},
        )
        assert short.status_code == 422
        await _setup_owner(rig)
        cookie = rig.client.cookies.get("hnyzon_session")
        assert cookie
        assert (await rig.client.get("/api/v1/overview")).status_code == 200
        again = await rig.client.post(
            "/api/v1/auth/setup",
            json={"email": "b@example.com", "password": PASSWORD, "setup_code": SETUP},
        )
        assert again.status_code == 409
        status = (await rig.client.get("/api/v1/auth/status")).json()
        assert (
            status["setup_required"] is False
            and status["authenticated"] is True
            and status["user"]["role"] == "owner"
        )
        set_cookie = (
            await _other_client(rig).post(
                "/api/v1/auth/login", json={"email": "owner@example.com", "password": PASSWORD}
            )
        ).headers["set-cookie"]
        assert "HttpOnly" in set_cookie and "SameSite=strict" in set_cookie


async def test_login_logout_and_generic_failures(sqlite_db: Database, tmp_path: Path) -> None:
    async with _local(sqlite_db, tmp_path) as rig:
        await _setup_owner(rig)
        async with _other_client(rig) as other:
            wrong = await other.post(
                "/api/v1/auth/login",
                json={"email": "owner@example.com", "password": "not the password"},
            )
            unknown = await other.post(
                "/api/v1/auth/login", json={"email": "ghost@example.com", "password": PASSWORD}
            )
            assert (
                wrong.status_code == unknown.status_code == 401
                and wrong.json()["error"]["message"] == unknown.json()["error"]["message"]
            )
            ok = await other.post(
                "/api/v1/auth/login", json={"email": "owner@example.com", "password": PASSWORD}
            )
            assert (
                ok.status_code == 200
                and (await other.get("/api/v1/auth/me")).json()["role"] == "owner"
            )
            assert (await other.post("/api/v1/auth/logout", json={})).status_code == 200
            assert (await other.get("/api/v1/auth/me")).status_code == 401
        assert (
            await rig.client.get("/api/v1/auth/me")
        ).status_code == 200  # the first session is a different session


async def test_a_cross_origin_request_with_a_session_is_refused(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with _local(sqlite_db, tmp_path) as rig:
        await _setup_owner(rig)
        evil = await rig.client.post(
            "/api/v1/kill-switch/engage",
            json={"reason": "x"},
            headers={"origin": "https://evil.example"},
        )
        assert evil.status_code == 403 and "cross-origin" in evil.json()["error"]["message"]
        same = await rig.client.post(
            "/api/v1/kill-switch/engage",
            json={"reason": "drill"},
            headers={"origin": "http://test"},
        )
        assert same.status_code != 403


async def test_going_live_needs_mfa_then_compliance_then_evidence(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with _local(sqlite_db, tmp_path) as rig:
        await _setup_owner(rig)
        strategy = await rig.setup_strategy()
        async with sqlite_db.session(
            TENANT
        ) as session:  # a strategy aimed at a real-money venue (a paper broker moves no real money)
            row = (
                await session.execute(select(Strategy).where(Strategy.id == uuid.UUID(strategy)))
            ).scalar_one()
            row.config = {**row.config, "broker_key": "bybit-ab12cd34"}

        no_mfa = await rig.client.post(
            f"/api/v1/strategies/{strategy}/state",
            json={"to": "live", "acknowledge_real_money": True},
        )
        assert no_mfa.status_code == 403 and no_mfa.json()["error"]["missing_input"] == "mfa"

        await _enable_mfa(rig)
        blocked = await rig.client.post(
            f"/api/v1/strategies/{strategy}/state",
            json={"to": "live", "acknowledge_real_money": True},
        )
        assert blocked.status_code == 409
        assert "terms" in str(blocked.json()) and "country" in str(blocked.json())

        for document, version in DOCUMENTS.items():
            assert (
                await rig.client.post(
                    "/api/v1/compliance/accept", json={"document": document, "version": version}
                )
            ).status_code == 200
        assert (
            await rig.client.post("/api/v1/compliance/jurisdiction", json={"jurisdiction": "GB"})
        ).status_code == 200
        status = (await rig.client.get("/api/v1/compliance")).json()
        assert all(row["allowed"] for row in status["live"] if row["venue"] in {"bybit", "mt5"})

        after = await rig.client.post(
            f"/api/v1/strategies/{strategy}/state",
            json={"to": "live", "acknowledge_real_money": True},
        )
        assert after.status_code == 409 and "not earned live trading" in str(
            after.json()
        )  # only the paper evidence is left to refuse it


async def test_india_stays_switched_off_until_the_operator_flag_clears_it(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with _local(sqlite_db, tmp_path) as rig:
        await _setup_owner(rig)
        for document, version in DOCUMENTS.items():
            await rig.client.post(
                "/api/v1/compliance/accept", json={"document": document, "version": version}
            )
        await rig.client.post("/api/v1/compliance/jurisdiction", json={"jurisdiction": "IN"})
        status = (await rig.client.get("/api/v1/compliance")).json()
        assert all(not row["allowed"] and "counsel" in row["reasons"][0] for row in status["live"])
    async with make_rig(
        sqlite_db,
        tmp_path / "b",
        auth_mode="local",
        setup_token=SecretStr(SETUP),
        region_flags={"IN_LIVE_DHAN": True},
    ) as rig:
        r = await rig.client.post(
            "/api/v1/auth/login", json={"email": "owner@example.com", "password": PASSWORD}
        )
        assert r.status_code == 200
        status = (await rig.client.get("/api/v1/compliance")).json()
        by_venue = {row["venue"]: row for row in status["live"]}
        assert by_venue["dhan"]["allowed"] is True and by_venue["bybit"]["allowed"] is False


async def test_stale_documents_unknown_documents_and_bad_jurisdictions_are_refused(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with _local(sqlite_db, tmp_path) as rig:
        await _setup_owner(rig)
        assert (
            await rig.client.post(
                "/api/v1/compliance/accept", json={"document": "terms", "version": "1999-01-01"}
            )
        ).status_code == 409
        assert (
            await rig.client.post("/api/v1/compliance/jurisdiction", json={"jurisdiction": "USA"})
        ).status_code == 422
        assert (
            await rig.client.post("/api/v1/compliance/jurisdiction", json={"jurisdiction": "1X"})
        ).status_code == 409
        text = (await rig.client.get("/api/v1/compliance/documents/risk_disclosure")).json()
        assert (
            text["version"] == DOCUMENTS["risk_disclosure"]
            and "not investment advice" in text["text"].lower()
        )
        assert (await rig.client.get("/api/v1/compliance/documents/nope")).status_code == 404
        meta = (await rig.client.get("/api/v1/meta")).json()
        assert "not investment advice" in meta["disclaimer"] and meta["auth_mode"] == "local"


async def test_user_management_and_roles_over_http(sqlite_db: Database, tmp_path: Path) -> None:
    async with _local(sqlite_db, tmp_path) as rig:
        await _setup_owner(rig)
        needs_mfa = await rig.client.post(
            "/api/v1/users", json={"email": "v@example.com", "password": PASSWORD, "role": "viewer"}
        )
        assert needs_mfa.status_code == 403 and needs_mfa.json()["error"]["missing_input"] == "mfa"
        await _enable_mfa(rig)
        created = await rig.client.post(
            "/api/v1/users", json={"email": "v@example.com", "password": PASSWORD, "role": "viewer"}
        )
        assert created.status_code == 200
        listed = (await rig.client.get("/api/v1/users")).json()
        assert {u["email"] for u in listed["items"]} == {"owner@example.com", "v@example.com"}
        assert all("password" not in str(u) and "totp" not in str(u) for u in listed["items"])

        async with _other_client(rig) as viewer:
            assert (
                await viewer.post(
                    "/api/v1/auth/login", json={"email": "v@example.com", "password": PASSWORD}
                )
            ).status_code == 200
            assert (await viewer.get("/api/v1/overview")).status_code == 200
            denied = await viewer.post("/api/v1/kill-switch/engage", json={"reason": "x"})
            assert denied.status_code == 403 and "viewer" in denied.json()["error"]["message"]
            assert (await viewer.get("/api/v1/users")).status_code == 403
            assert (await viewer.get("/api/v1/audit")).status_code == 403
            assert (await viewer.get("/api/v1/privacy/export")).status_code == 403

        owner_id = (await rig.client.get("/api/v1/auth/me")).json()["id"]
        assert (
            await rig.client.post(f"/api/v1/users/{owner_id}/role", json={"role": "viewer"})
        ).status_code == 409  # not yourself
        assert (await rig.client.delete(f"/api/v1/users/{owner_id}")).status_code == 409
        viewer_id = next(u["id"] for u in listed["items"] if u["email"] == "v@example.com")
        assert (
            await rig.client.post(f"/api/v1/users/{viewer_id}/role", json={"role": "trader"})
        ).status_code == 200
        assert (await rig.client.delete(f"/api/v1/users/{viewer_id}")).status_code == 200


async def test_actions_are_attributed_to_the_signed_in_user_not_an_email(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with _local(sqlite_db, tmp_path) as rig:
        await _setup_owner(rig)
        await rig.client.post("/api/v1/kill-switch/engage", json={"reason": "drill"})
        owner_id = (await rig.client.get("/api/v1/auth/me")).json()["id"]
        audit = (await rig.client.get("/api/v1/audit")).json()
        actors = {row["actor"] for row in audit["items"]}
        assert f"user:{owner_id}" in actors
        assert not any("@" in actor for actor in actors)


async def test_support_access_over_http_is_consented_read_only_and_revocable(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with _local(sqlite_db, tmp_path) as rig:
        await _setup_owner(rig)
        await _enable_mfa(rig)
        r = await rig.client.post(
            "/api/v1/users",
            json={"email": "ops@example.com", "password": PASSWORD, "role": "admin"},
        )
        admin_id = r.json()["id"]
        grant = await rig.client.post(
            "/api/v1/impersonation/grant",
            json={"operator_id": admin_id, "reason": "please look at my setup", "minutes": 30},
        )
        assert grant.status_code == 200
        grant_id = grant.json()["id"]
        assert (await rig.client.get("/api/v1/impersonation")).json()["items"][0]["active"] is True

        async with _other_client(rig) as ops:
            assert (
                await ops.post(
                    "/api/v1/auth/login", json={"email": "ops@example.com", "password": PASSWORD}
                )
            ).status_code == 200
            assert (await ops.get("/api/v1/admin/overview")).json()["audit_chain_ok"] is True
            assert (
                await ops.post(
                    "/api/v1/impersonation/grant",
                    json={"operator_id": admin_id, "reason": "give myself access", "minutes": 30},
                )
            ).status_code == 403
            assert (
                await ops.post("/api/v1/admin/impersonate", json={"grant_id": str(uuid.uuid4())})
            ).status_code == 403  # no such consent
            started = await ops.post("/api/v1/admin/impersonate", json={"grant_id": grant_id})
            assert started.status_code == 200 and started.json()["read_only"] is True
            me = (await ops.get("/api/v1/auth/me")).json()
            assert me["role"] == "viewer" and me["support_session"] is True
            assert (await ops.get("/api/v1/overview")).status_code == 200
            assert (
                await ops.post("/api/v1/kill-switch/engage", json={"reason": "x"})
            ).status_code == 403

            assert (
                await rig.client.post(f"/api/v1/impersonation/{grant_id}/revoke", json={})
            ).status_code == 200
            assert (
                await ops.get("/api/v1/overview")
            ).status_code == 401  # the consent is gone, so is the session
        audit = (await rig.client.get("/api/v1/audit?limit=200")).json()["items"]
        actions = [row["action"] for row in audit]
        assert {"impersonation.granted", "impersonation.started", "impersonation.revoked"} <= set(
            actions
        )


async def test_the_admin_console_and_plan_changes(sqlite_db: Database, tmp_path: Path) -> None:
    async with _local(sqlite_db, tmp_path) as rig:
        await _setup_owner(rig)
        await _enable_mfa(rig)
        await rig.client.post(
            "/api/v1/users",
            json={"email": "ops@example.com", "password": PASSWORD, "role": "admin"},
        )
        async with _other_client(rig) as ops:
            await ops.post(
                "/api/v1/auth/login", json={"email": "ops@example.com", "password": PASSWORD}
            )
            overview = (await ops.get("/api/v1/admin/overview")).json()
            assert overview["plan"]["name"] == "self_host" and "services" in overview
            assert (
                await ops.post("/api/v1/admin/plan", json={"plan": "platinum"})
            ).status_code == 402
            assert (await ops.post("/api/v1/admin/plan", json={"plan": "free"})).json()[
                "name"
            ] == "free"
            override = await ops.post(
                "/api/v1/compliance/override",
                json={"venue": "bybit", "allowed": True, "reference": "counsel memo 12"},
            )
            assert override.status_code == 409  # no jurisdiction declared yet
        usage = (await rig.client.get("/api/v1/usage")).json()
        assert usage["plan"]["name"] == "free" and usage["usage"]["strategies"] == 0


async def test_the_free_plan_stops_a_third_strategy_and_a_live_broker(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        await rig.stack.quotas.set_plan(TENANT, "free")
        for n in range(2):
            r = await rig.client.post(
                "/api/v1/strategies",
                json={"name": f"strategy-{n}", "instrument": "XAUUSD", "timeframe": "M15"},
            )
            assert r.status_code == 201
        third = await rig.client.post(
            "/api/v1/strategies",
            json={"name": "strategy-3", "instrument": "XAUUSD", "timeframe": "M15"},
        )
        assert third.status_code == 402 and third.json()["error"]["code"] == "quota_exceeded"
        live = await rig.client.post(
            "/api/v1/settings/brokers",
            json={
                "venue": "bybit",
                "environment": "LIVE",
                "label": "live account",
                "credentials": {"api_key": "k", "api_secret": "s"},
                "attest_trade_only": True,
                "live_acknowledged": True,
            },
        )
        assert live.status_code == 402 and "paper-only" in live.json()["error"]["message"]


async def test_privacy_export_and_erase_over_http(sqlite_db: Database, tmp_path: Path) -> None:
    async with _local(sqlite_db, tmp_path) as rig:
        await _setup_owner(rig)
        exported = await rig.client.get("/api/v1/privacy/export")
        assert (
            exported.status_code == 200 and "attachment" in exported.headers["content-disposition"]
        )
        body = exported.json()
        assert (
            body["format"] == "hnyzon-export-1"
            and "scrypt" not in exported.text
            and "totp" not in exported.text.lower().replace("totp_last_step", "")
        )
        no_mfa = await rig.client.post("/api/v1/privacy/erase", json={"confirm_name": "acme"})
        assert no_mfa.status_code == 403 and no_mfa.json()["error"]["missing_input"] == "mfa"
        await _enable_mfa(rig)
        refused = await rig.client.post("/api/v1/privacy/erase", json={"confirm_name": "acme"})
        assert (
            refused.status_code == 409 and "privileged" in refused.json()["error"]["message"]
            if "error" in refused.json()
            else "privileged" in str(refused.json())
        )


async def test_billing_webhooks_change_the_plan_only_when_signed(
    sqlite_db: Database, tmp_path: Path
) -> None:
    import hashlib
    import hmac
    import json
    import time

    async with make_rig(
        sqlite_db,
        tmp_path,
        stripe_webhook_secret=SecretStr("whsec_test"),
        stripe_price_ids={"pro": "price_1"},
    ) as rig:  # secret-scan: allow
        body = json.dumps(
            {
                "id": "evt_1",
                "type": "checkout.session.completed",
                "data": {"object": {"metadata": {"tenant_id": str(TENANT), "plan": "pro"}}},
            }
        ).encode()
        t = str(int(time.time()))
        signature = hmac.new(b"whsec_test", f"{t}.".encode() + body, hashlib.sha256).hexdigest()
        forged = await rig.client.post(
            "/api/v1/billing/webhooks/stripe",
            content=body,
            headers={"stripe-signature": f"t={t},v1={'0' * 64}"},
        )
        assert forged.status_code == 400
        assert (await rig.stack.quotas.plan_of(TENANT)).name == "self_host"
        ok = await rig.client.post(
            "/api/v1/billing/webhooks/stripe",
            content=body,
            headers={"stripe-signature": f"t={t},v1={signature}"},
        )
        assert ok.json() == {"status": "applied", "plan": "pro"}
        assert (await rig.stack.quotas.plan_of(TENANT)).name == "pro"
        assert (
            await rig.client.post("/api/v1/billing/webhooks/paypal", content=b"{}")
        ).status_code == 404
        irrelevant = json.dumps(
            {"id": "e", "type": "invoice.paid", "data": {"object": {}}}
        ).encode()
        sig2 = hmac.new(b"whsec_test", f"{t}.".encode() + irrelevant, hashlib.sha256).hexdigest()
        assert (
            await rig.client.post(
                "/api/v1/billing/webhooks/stripe",
                content=irrelevant,
                headers={"stripe-signature": f"t={t},v1={sig2}"},
            )
        ).json() == {"status": "ignored"}
        big = await rig.client.post("/api/v1/billing/webhooks/stripe", content=b"x" * 70000)
        assert big.status_code == 413


async def test_the_chart_socket_needs_a_login(sqlite_db: Database, tmp_path: Path) -> None:
    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    async with _local(sqlite_db, tmp_path) as rig:
        with (
            TestClient(rig.app) as sync,
            pytest.raises(WebSocketDisconnect),
            sync.websocket_connect("/api/v1/ws/chart/M15?instrument=XAUUSD"),
        ):
            pass


async def test_an_empty_setup_token_setting_never_means_no_code_is_needed(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path, auth_mode="local", setup_token=SecretStr("")) as rig:
        refused = await rig.client.post(
            "/api/v1/auth/setup",
            json={"email": "owner@example.com", "password": PASSWORD, "setup_code": ""},
        )
        assert refused.status_code == 401
        assert (await rig.client.get("/api/v1/auth/status")).json()["setup_required"] is True
