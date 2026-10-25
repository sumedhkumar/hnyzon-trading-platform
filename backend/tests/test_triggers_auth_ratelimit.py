"""FR-M2-02: rate limiting, token/HMAC authentication, replay window, credential lifecycle."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.core.clock import FakeClock, SequentialIdGenerator
from app.platform.audit import AuditLog
from app.platform.db import models as m
from app.platform.db.session import Database
from app.platform.kv import InMemoryKV
from app.platform.vault_local import LocalEncryptedVault, generate_key
from app.triggers.auth import (
    PayloadTooLargeError,
    WebhookAuthenticator,
    WebhookAuthError,
    make_credential_id,
    sign,
    tenant_of_credential,
    tokens_match,
)
from app.triggers.credentials import (
    CredentialNotFoundError,
    create_credential,
    list_credentials,
    revoke_credential,
    rotate_credential,
)
from app.triggers.ratelimit import RateLimiter
from tests.dbutil import u

A, B = u(9001), u(9002)


# ---- rate limiter -----------------------------------------------------------------------------
async def test_rate_limit_allows_up_to_the_limit_then_denies_with_a_reason(
    clock: FakeClock,
) -> None:
    rl = RateLimiter(InMemoryKV(clock), clock)
    decisions = [await rl.check("tenant", "t1", 5) for _ in range(7)]
    assert [d.allowed for d in decisions] == [True] * 5 + [False] * 2
    assert [d.remaining for d in decisions[:5]] == [4, 3, 2, 1, 0]
    denied = decisions[-1]
    assert denied.retry_after >= 1 and denied.scope == "tenant" and denied.limit == 5
    assert (
        denied.reason == f"tenant rate limit of 5 per 60s exceeded; retry in {denied.retry_after}s"
    )


async def test_rate_limit_is_per_identity_and_recovers_after_the_window(clock: FakeClock) -> None:
    rl = RateLimiter(InMemoryKV(clock), clock)
    for _ in range(3):
        await rl.check("tenant", "t1", 3)
    assert not (await rl.check("tenant", "t1", 3)).allowed
    assert (await rl.check("tenant", "t2", 3)).allowed  # another tenant is unaffected
    clock.advance(seconds=125)  # two full windows later
    assert (await rl.check("tenant", "t1", 3)).allowed


async def test_sliding_window_weights_the_previous_window(clock: FakeClock) -> None:
    clock.set(clock.now().replace(second=50))
    rl = RateLimiter(InMemoryKV(clock), clock)
    for _ in range(10):
        assert (await rl.check("ip", "x", 10)).allowed
    clock.advance(seconds=15)  # 5s into the next window: ~92% of the old window still counts
    assert not (await rl.check("ip", "x", 10)).allowed
    clock.advance(seconds=50)  # 55s in: almost none of it counts
    assert (await rl.check("ip", "x", 10)).allowed


async def test_check_all_returns_the_worst_denial_or_tightest_allowance(clock: FakeClock) -> None:
    rl = RateLimiter(InMemoryKV(clock), clock)
    ok = await rl.check_all([("tenant", "t", 100), ("ip", "1.2.3.4", 3)])
    assert ok.allowed and ok.scope == "ip" and ok.remaining == 2
    for _ in range(3):
        await rl.check("ip", "1.2.3.4", 3)
    denied = await rl.check_all([("tenant", "t", 100), ("ip", "1.2.3.4", 3)])
    assert not denied.allowed and denied.scope == "ip"


# ---- credential id / primitives ---------------------------------------------------------------
def test_credential_id_encodes_the_tenant() -> None:
    cid = make_credential_id(A, "abcdefghijklmnopqrst")
    assert cid.startswith("whk_") and tenant_of_credential(cid) == A
    for bad in ("", "whk_zz_abc", "token", cid.upper(), cid + "!"):
        with pytest.raises(WebhookAuthError) as e:
            tenant_of_credential(bad)
        assert e.value.reason == "malformed_credential"


def test_tokens_match_is_exact_and_length_independent() -> None:
    assert tokens_match("s3cret", "s3cret")
    assert not tokens_match("s3cret", "s3cret ") and not tokens_match("", "s3cret")
    assert not tokens_match("a" * 10_000, "s3cret")


def test_sign_is_deterministic_and_binds_timestamp_and_body() -> None:
    s = sign("k", 1000, b'{"a":1}')
    assert s == sign("k", 1000, b'{"a":1}') and s.startswith("sha256=") and len(s) == 71
    assert s != sign("k", 1001, b'{"a":1}') and s != sign("k", 1000, b'{"a":2}')
    assert s != sign("other", 1000, b'{"a":1}')


# ---- authenticator + credentials --------------------------------------------------------------
class World:
    def __init__(self, db: Database, vault: LocalEncryptedVault, clock: FakeClock) -> None:
        self.db, self.vault, self.clock = db, vault, clock
        self.ids = SequentialIdGenerator(5000)
        self.kv = InMemoryKV(clock)
        self.auth = WebhookAuthenticator(db, vault, self.kv, clock, replay_window_seconds=300,
                                         max_body_bytes=1024)  # fmt: skip

    async def new(self, tenant: uuid.UUID = A, mode: str = "token", label: str = "tv"):
        return await create_credential(self.db, self.vault, self.clock, self.ids, tenant,
                                       label=label, mode=mode, actor="tester")  # type: ignore[arg-type]  # fmt: skip

    def hmac_headers(self, secret: str, body: bytes, ts: int | None = None) -> dict[str, str]:
        stamp = int(self.clock.now().timestamp()) if ts is None else ts
        return {"X-Hnyzon-Timestamp": str(stamp), "X-Hnyzon-Signature": sign(secret, stamp, body)}


@pytest.fixture
async def world(sqlite_db: Database, tmp_path, clock: FakeClock) -> World:
    for t, name in ((A, "a"), (B, "b")):
        async with sqlite_db.session(t) as s:
            s.add(m.Tenant(id=t, name=name, created_at=clock.now()))
    return World(
        sqlite_db, LocalEncryptedVault(tmp_path / "vault.json", SecretStr(generate_key())), clock
    )


async def test_token_mode_accepts_header_query_and_body_token(world: World) -> None:
    cred = await world.new()
    body = b'{"action":"buy"}'
    for kw in (
        {"headers": {"X-Hnyzon-Token": cred.secret}},
        {"headers": {}, "query_token": cred.secret},
        {"headers": {}, "body": json.dumps({"passphrase": cred.secret}).encode()},
        {"headers": {}, "body": json.dumps({"token": cred.secret, "x": 1}).encode()},
    ):
        result = await world.auth.authenticate(
            cred.credential_id,
            body=kw.get("body", body),
            headers=kw["headers"],  # type: ignore[arg-type]
            query_token=kw.get("query_token"),  # type: ignore[arg-type]
        )
        assert (result.tenant_id, result.mode, result.label) == (A, "token", "tv")
    (info,) = await list_credentials(world.db, A)
    assert info.last_used_at == world.clock.now() and info.revoked_at is None


@pytest.mark.parametrize(
    "supplied", [None, "", "wrong", "wrong-secret-of-the-right-shape-0123456789"]
)
async def test_token_mode_rejects_missing_or_wrong_tokens(
    world: World, supplied: str | None
) -> None:
    cred = await world.new()
    headers = {"X-Hnyzon-Token": supplied} if supplied else {}
    with pytest.raises(WebhookAuthError) as e:
        await world.auth.authenticate(cred.credential_id, body=b"{}", headers=headers)
    assert e.value.reason == "bad_token" and str(e.value) == "authentication failed"


async def test_hmac_mode_accepts_a_valid_signature_once(world: World) -> None:
    cred = await world.new(mode="hmac")
    body = b'{"strategy":"s1","action":"buy"}'
    headers = world.hmac_headers(cred.secret, body)
    result = await world.auth.authenticate(cred.credential_id, body=body, headers=headers)
    assert result.mode == "hmac"
    with pytest.raises(WebhookAuthError) as e:  # exact replay of a captured request
        await world.auth.authenticate(cred.credential_id, body=body, headers=headers)
    assert e.value.reason == "replayed"


async def test_hmac_rejections(world: World) -> None:
    cred = await world.new(mode="hmac")
    body = b'{"a":1}'
    now = int(world.clock.now().timestamp())

    async def reason(headers: dict[str, str], payload: bytes = body) -> str:
        with pytest.raises(WebhookAuthError) as e:
            await world.auth.authenticate(cred.credential_id, body=payload, headers=headers)
        return e.value.reason

    good = world.hmac_headers(cred.secret, body)
    assert await reason({}) == "missing_signature"
    assert await reason({"X-Hnyzon-Timestamp": str(now)}) == "missing_signature"
    assert await reason({**good, "X-Hnyzon-Timestamp": "yesterday"}) == "bad_timestamp"
    assert await reason(world.hmac_headers(cred.secret, body, ts=now - 301)) == "stale_timestamp"
    assert await reason(world.hmac_headers(cred.secret, body, ts=now + 301)) == "stale_timestamp"
    assert await reason(good, b'{"a":2}') == "bad_signature"  # body tampered after signing
    assert await reason(world.hmac_headers("not-the-secret", body)) == "bad_signature"
    near = world.hmac_headers(cred.secret, body, ts=now - 299)  # inside the window: accepted
    assert (
        await world.auth.authenticate(cred.credential_id, body=body, headers=near)
    ).label == "tv"


async def test_unknown_revoked_and_cross_tenant_credentials_are_indistinguishable(
    world: World,
) -> None:
    cred = await world.new()
    other = await world.new(tenant=B, label="b-tv")
    await revoke_credential(world.db, world.vault, world.clock, world.ids, A, cred.credential_id)
    forged = make_credential_id(
        A, other.credential_id.split("_", 2)[2]
    )  # A's tenant, B's random part

    async def reason(cid: str, token: str) -> str:
        with pytest.raises(WebhookAuthError) as e:
            await world.auth.authenticate(cid, body=b"{}", headers={"X-Hnyzon-Token": token})
        assert str(e.value) == "authentication failed"
        return e.value.reason

    assert await reason(cred.credential_id, cred.secret) == "revoked"
    assert await reason(forged, other.secret) == "unknown_credential"
    assert await reason(make_credential_id(A, "x" * 24), "anything") == "unknown_credential"
    assert await reason("whk_nonsense", "anything") == "malformed_credential"


async def test_oversize_body_is_rejected_before_any_lookup(world: World) -> None:
    with pytest.raises(PayloadTooLargeError) as e:
        await world.auth.authenticate("whk_malformed", body=b"x" * 1025, headers={})
    assert (e.value.size, e.value.limit) == (1025, 1024) and e.value.status == 413


async def test_missing_vault_secret_fails_closed(world: World) -> None:
    cred = await world.new()
    await world.vault.revoke(f"webhook:{cred.credential_id}")
    with pytest.raises(WebhookAuthError) as e:
        await world.auth.authenticate(
            cred.credential_id, body=b"{}", headers={"X-Hnyzon-Token": cred.secret}
        )
    assert e.value.reason == "secret_missing"


async def test_rotation_revocation_listing_and_audit_trail(world: World) -> None:
    cred = await world.new()
    rotated = await rotate_credential(world.db, world.vault, world.clock, world.ids, A,
                                      cred.credential_id, actor="alice")  # fmt: skip
    assert rotated.secret != cred.secret and rotated.credential_id == cred.credential_id
    with pytest.raises(WebhookAuthError):
        await world.auth.authenticate(
            cred.credential_id, body=b"{}", headers={"X-Hnyzon-Token": cred.secret}
        )
    await world.auth.authenticate(
        cred.credential_id, body=b"{}", headers={"X-Hnyzon-Token": rotated.secret}
    )
    await revoke_credential(
        world.db, world.vault, world.clock, world.ids, A, cred.credential_id, actor="alice"
    )
    with pytest.raises(CredentialNotFoundError):
        await rotate_credential(
            world.db, world.vault, world.clock, world.ids, A, cred.credential_id
        )
    with pytest.raises(CredentialNotFoundError):
        await revoke_credential(
            world.db, world.vault, world.clock, world.ids, A, "whk_" + "0" * 32 + "_" + "y" * 20
        )
    (info,) = await list_credentials(world.db, A)
    assert info.revoked_at is not None and await list_credentials(world.db, B) == []
    async with world.db.session(A) as s:
        actions = [
            r.action
            for r in (await s.execute(select(m.AuditLogRow).order_by(m.AuditLogRow.seq))).scalars()
        ]
        assert actions == [
            "webhook.credential.create",
            "webhook.credential.rotate",
            "webhook.credential.revoke",
        ]
        assert (await AuditLog(s, world.clock, world.ids).verify()).ok
    assert "secret" not in json.dumps(actions)
    assert timedelta(0) == timedelta(0)
