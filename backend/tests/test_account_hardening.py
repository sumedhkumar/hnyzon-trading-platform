"""Second-pass hardening of sign-in: throttling by address, no downgrade of two-factor, tokens without a subject, blocking work off the event loop."""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from pydantic import SecretStr

from app.core.clock import FakeClock, SequentialIdGenerator
from app.platform import auth as auth_module
from app.platform.auth import AuthError, JwtAuth, LocalAuth, Role
from app.platform.bootstrap import ensure_default_tenant
from app.platform.db.session import Database
from tests.stack_rig import make_rig

PASSWORD = "a long enough passphrase"  # secret-scan: allow


async def test_repeated_sign_in_attempts_from_one_address_are_throttled_with_a_retry_hint(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(
        sqlite_db,
        tmp_path,
        auth_mode="local",
        setup_token=SecretStr("code-code-code"),
        login_rate_limit_per_minute=3,
    ) as rig:
        statuses = []
        for _ in range(5):
            r = await rig.client.post(
                "/api/v1/auth/login",
                json={"email": f"nobody{_}@example.com", "password": "wrong password here"},
            )
            statuses.append(r.status_code)
        assert statuses[:3] == [401, 401, 401] and statuses[3:] == [429, 429]
        limited = await rig.client.post(
            "/api/v1/auth/login", json={"email": "x@example.com", "password": "wrong password here"}
        )
        assert limited.status_code == 429 and int(limited.headers["retry-after"]) >= 1
        # a flood of guesses at the one-time setup code is slowed the same way
        for _ in range(3):
            await rig.client.post(
                "/api/v1/auth/setup",
                json={"email": "o@example.com", "password": PASSWORD, "setup_code": f"guess-{_}"},
            )
        blocked = await rig.client.post(
            "/api/v1/auth/setup",
            json={"email": "o@example.com", "password": PASSWORD, "setup_code": "code-code-code"},
        )
        assert blocked.status_code == 429


async def test_an_enabled_authenticator_cannot_be_silently_replaced_or_downgraded(
    sqlite_db: Database, clock: FakeClock
) -> None:
    tenant = await ensure_default_tenant(sqlite_db, clock)
    auth = LocalAuth(sqlite_db, clock, SequentialIdGenerator(100), tenant)
    uid = await auth.create_user("a@example.com", PASSWORD, Role.OWNER)
    secret, _ = await auth.begin_mfa(uid)
    step = int(clock.now().timestamp()) // 30
    assert await auth.confirm_mfa(uid, auth_module.totp_code(secret, step))
    with pytest.raises(AuthError, match="already on"):
        await auth.begin_mfa(uid)
    assert await auth.mfa_enabled(uid)  # still on: abandoning an enrolment cannot switch it off


async def test_work_that_blocks_is_not_done_on_the_event_loop(
    sqlite_db: Database, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real = asyncio.to_thread

    async def spy(fn: Any, /, *args: Any, **kwargs: Any) -> Any:
        calls.append(getattr(fn, "__name__", str(fn)))
        return await real(fn, *args, **kwargs)

    monkeypatch.setattr(auth_module.asyncio, "to_thread", spy)
    tenant = await ensure_default_tenant(sqlite_db, clock)
    auth = LocalAuth(sqlite_db, clock, SequentialIdGenerator(100), tenant)
    await auth.create_user("a@example.com", PASSWORD)
    await auth.login("a@example.com", PASSWORD)
    with pytest.raises(AuthError):
        await auth.login("ghost@example.com", PASSWORD)
    assert "hash_password" in calls and "verify_password" in calls and "_verify_decoy" in calls


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


async def test_a_token_without_a_subject_is_refused(clock: FakeClock) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    numbers = key.public_key().public_numbers()
    jwks = {
        "keys": [
            {
                "kty": "RSA",
                "kid": "k1",
                "n": _b64(numbers.n.to_bytes(256, "big")),
                "e": _b64(numbers.e.to_bytes(3, "big")),
            }
        ]
    }
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=jwks))
    )
    auth = JwtAuth(
        issuer="https://idp.example",
        audience="hnyzon",
        jwks_url="https://idp.example/jwks",
        clock=clock,
        client=client,
    )

    def mint(**claims: Any) -> str:
        body = {
            "iss": "https://idp.example",
            "aud": "hnyzon",
            "exp": clock.now().timestamp() + 600,
            "tenant_id": str(uuid.UUID(int=77)),
            "role": "trader",
            **claims,
        }
        head = _b64(json.dumps({"alg": "RS256", "kid": "k1"}).encode())
        payload = _b64(json.dumps(body).encode())
        return f"{head}.{payload}.{_b64(key.sign(f'{head}.{payload}'.encode(), padding.PKCS1v15(), hashes.SHA256()))}"

    assert (
        await auth.authenticate({"authorization": "Bearer " + mint()}, {}) is None
    )  # everyone without a subject would be the same person
    assert await auth.authenticate({"authorization": "Bearer " + mint(sub="")}, {}) is None
    assert (
        await auth.authenticate({"authorization": "Bearer " + mint(sub="user-1")}, {}) is not None
    )
    _ = hashes
