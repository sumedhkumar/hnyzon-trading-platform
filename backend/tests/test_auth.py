"""FR-M11-01/03: passwords, TOTP, sessions, lock-out, roles, JWT verification, consented support sessions."""

from __future__ import annotations

import base64
import json
import uuid
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.core.clock import FakeClock, SequentialIdGenerator
from app.platform.auth import (
    LOCKOUT,
    MAX_FAILED_LOGINS,
    NO_AUTH_USER_ID,
    ROLE_PERMISSIONS,
    AuthError,
    ForbiddenError,
    JwtAuth,
    LocalAuth,
    NoAuth,
    Permission,
    Principal,
    Role,
    check_permission,
    hash_password,
    new_totp_secret,
    otpauth_uri,
    totp_code,
    verify_password,
    verify_totp,
)
from app.platform.bootstrap import default_tenant_id, ensure_default_tenant
from app.platform.db.session import Database
from app.platform.impersonation import ImpersonationError, ImpersonationService

PASSWORD = "correct horse battery staple"  # secret-scan: allow


async def _local(db: Database, clock: FakeClock) -> tuple[LocalAuth, uuid.UUID]:
    tenant = await ensure_default_tenant(db, clock)
    return LocalAuth(db, clock, SequentialIdGenerator(9_000), tenant), tenant


# ---- primitives ---------------------------------------------------------------------------------------------------------------------
def test_password_hashing_is_salted_and_verifies_only_the_right_password() -> None:
    first, second = hash_password(PASSWORD), hash_password(PASSWORD)
    assert first != second
    assert verify_password(PASSWORD, first)
    assert not verify_password(PASSWORD + "x", first)
    assert not verify_password(PASSWORD, "not-a-hash")
    assert not verify_password(PASSWORD, "bcrypt$1$2$3$4$5")


def test_totp_matches_the_rfc_6238_vector_and_rejects_replays_and_bad_input() -> None:
    secret = base64.b32encode(b"12345678901234567890").decode().rstrip("=")
    assert totp_code(secret, 59 // 30, digits=8) == "94287082"  # RFC 6238 appendix B
    clock = FakeClock()
    now = clock.now()
    step = int(now.timestamp()) // 30
    code = totp_code(secret, step)
    assert verify_totp(secret, code, now) == step
    assert (
        verify_totp(secret, code, now, last_step=step) is None
    )  # the same code cannot be used twice
    assert (
        verify_totp(secret, totp_code(secret, step - 1), now) == step - 1
    )  # one step of clock skew is accepted
    assert verify_totp(secret, totp_code(secret, step - 5), now) is None
    assert verify_totp(secret, "abcdef", now) is None
    assert verify_totp(secret, "12345", now) is None
    uri = otpauth_uri(new_totp_secret(), "a@b.co")
    assert uri.startswith("otpauth://totp/Hnyzon:a%40b.co?secret=")


def test_roles_grant_least_privilege_and_going_live_needs_mfa() -> None:
    def who(role: Role, mfa: bool = True) -> Principal:
        return Principal(uuid.uuid4(), uuid.uuid4(), "x@y.z", role, mfa)

    viewer, trader, owner, admin = (
        who(Role.VIEWER),
        who(Role.TRADER),
        who(Role.OWNER),
        who(Role.ADMIN),
    )
    assert ROLE_PERMISSIONS[Role.VIEWER] == {Permission.READ}
    check_permission(trader, Permission.TRADE)
    check_permission(trader, Permission.KILL_SWITCH_ENGAGE)
    for denied in (
        Permission.PROMOTE_LIVE,
        Permission.LIMITS_WRITE,
        Permission.SECRETS_WRITE,
        Permission.KILL_SWITCH_RELEASE,
        Permission.USERS_MANAGE,
    ):
        with pytest.raises(ForbiddenError):
            check_permission(trader, denied)
    with pytest.raises(ForbiddenError):
        check_permission(viewer, Permission.TRADE)
    with pytest.raises(ForbiddenError):  # an operator has no trading powers of its own
        check_permission(admin, Permission.TRADE)
    check_permission(admin, Permission.ADMIN_CONSOLE)
    with pytest.raises(ForbiddenError):  # the owner is not an operator
        check_permission(owner, Permission.ADMIN_CONSOLE)
    check_permission(owner, Permission.PROMOTE_LIVE)
    with pytest.raises(ForbiddenError, match="multi-factor") as info:
        check_permission(who(Role.OWNER, mfa=False), Permission.PROMOTE_LIVE)
    assert info.value.missing_input == "mfa"
    check_permission(
        who(Role.OWNER, mfa=False), Permission.KILL_SWITCH_RELEASE
    )  # safety actions are never locked behind a device


def test_the_audit_identity_is_a_user_id_never_an_email() -> None:
    uid = uuid.uuid4()
    p = Principal(uid, uuid.uuid4(), "person@example.com", Role.OWNER, True)
    assert p.actor == f"user:{uid}" and "@" not in p.actor
    assert Principal(NO_AUTH_USER_ID, uid, "x", Role.OWNER, True).actor == "user:owner"
    assert "via admin" in Principal(uid, uid, "x", Role.VIEWER, False, None, uuid.uuid4()).actor


async def test_no_auth_is_the_owner_of_the_default_tenant() -> None:
    tenant = default_tenant_id("t")
    principal = await NoAuth(tenant).authenticate({}, {})
    assert principal is not None and principal.role is Role.OWNER and principal.tenant_id == tenant


# ---- local accounts ------------------------------------------------------------------------------------------------------------------------
async def test_signing_in_creates_a_revocable_session(
    sqlite_db: Database, clock: FakeClock
) -> None:
    auth, _ = await _local(sqlite_db, clock)
    await auth.create_user("Owner@Example.com", PASSWORD, Role.OWNER)
    assert await auth.user_count() == 1
    token, principal = await auth.login("owner@example.com", PASSWORD)
    assert principal.role is Role.OWNER and not principal.mfa_verified
    assert (await auth.authenticate({}, {"hnyzon_session": token})) is not None
    assert (await auth.authenticate({"authorization": f"Bearer {token}"}, {})) is not None
    assert await auth.authenticate({}, {}) is None
    assert await auth.authenticate({}, {"hnyzon_session": "not-a-token"}) is None
    await auth.logout(token)
    assert await auth.authenticate_token(token) is None


async def test_sessions_expire(sqlite_db: Database, clock: FakeClock) -> None:
    auth, _ = await _local(sqlite_db, clock)
    await auth.create_user("a@example.com", PASSWORD)
    token, _ = await auth.login("a@example.com", PASSWORD)
    clock.advance(hours=13)
    assert await auth.authenticate_token(token) is None


async def test_a_wrong_login_says_nothing_about_which_part_was_wrong_and_locks_after_repeated_failures(
    sqlite_db: Database, clock: FakeClock
) -> None:
    auth, _ = await _local(sqlite_db, clock)
    await auth.create_user("a@example.com", PASSWORD)
    messages = set()
    for email, password in (
        ("a@example.com", "wrong password here"),
        ("nobody@example.com", PASSWORD),
    ):
        with pytest.raises(AuthError) as info:
            await auth.login(email, password)
        messages.add(info.value.message)
    assert len(messages) == 1
    for _ in range(MAX_FAILED_LOGINS - 1):
        with pytest.raises(AuthError):
            await auth.login("a@example.com", "wrong password here")
    with pytest.raises(AuthError, match="too many"):
        await auth.login(
            "a@example.com", PASSWORD
        )  # even the right password is refused while locked
    clock.advance(seconds=LOCKOUT.total_seconds() + 1)
    await auth.login("a@example.com", PASSWORD)


async def test_account_creation_rules(sqlite_db: Database, clock: FakeClock) -> None:
    auth, _ = await _local(sqlite_db, clock)
    with pytest.raises(AuthError):
        await auth.create_user("not-an-email", PASSWORD)
    with pytest.raises(AuthError):
        await auth.create_user("a@example.com", "short")
    await auth.create_user("a@example.com", PASSWORD)
    with pytest.raises(AuthError, match="already exists"):
        await auth.create_user("A@example.com", PASSWORD)


async def test_mfa_enrolment_then_login_needs_a_fresh_code(
    sqlite_db: Database, clock: FakeClock
) -> None:
    auth, _ = await _local(sqlite_db, clock)
    uid = await auth.create_user("a@example.com", PASSWORD)
    token, principal = await auth.login("a@example.com", PASSWORD)
    secret, uri = await auth.begin_mfa(uid)
    assert secret in uri and not await auth.mfa_enabled(uid)
    assert not await auth.confirm_mfa(uid, "000000", principal.session_id)
    step = int(clock.now().timestamp()) // 30
    assert await auth.confirm_mfa(uid, totp_code(secret, step), principal.session_id)
    assert await auth.mfa_enabled(uid)
    upgraded = await auth.authenticate_token(token)
    assert (
        upgraded is not None and upgraded.mfa_verified
    )  # the enrolling session is now an MFA session
    with pytest.raises(AuthError):  # no code
        await auth.login("a@example.com", PASSWORD)
    with pytest.raises(AuthError):  # the code used to enrol cannot be replayed to sign in
        await auth.login("a@example.com", PASSWORD, totp_code(secret, step))
    clock.advance(seconds=60)
    step = int(clock.now().timestamp()) // 30
    _, signed_in = await auth.login("a@example.com", PASSWORD, totp_code(secret, step))
    assert signed_in.mfa_verified


async def test_user_management_keeps_at_least_one_owner_and_ends_sessions_on_role_change(
    sqlite_db: Database, clock: FakeClock
) -> None:
    auth, _ = await _local(sqlite_db, clock)
    owner = await auth.create_user("owner@example.com", PASSWORD, Role.OWNER)
    viewer = await auth.create_user("view@example.com", PASSWORD, Role.VIEWER)
    token, _ = await auth.login("view@example.com", PASSWORD)
    await auth.set_role(viewer, Role.TRADER, actor="user:x")
    assert await auth.authenticate_token(token) is None
    with pytest.raises(ForbiddenError, match="at least one owner"):
        await auth.set_role(owner, Role.VIEWER, actor="user:x")
    with pytest.raises(ForbiddenError, match="at least one owner"):
        await auth.delete_user(owner, actor="user:x")
    await auth.delete_user(viewer, actor="user:x")
    assert [u["email"] for u in await auth.list_users()] == ["owner@example.com"]
    with pytest.raises(AuthError):
        await auth.set_role(uuid.uuid4(), Role.VIEWER, actor="user:x")


# ---- support access ------------------------------------------------------------------------------------------------------------------------------
async def test_support_access_needs_consent_is_read_only_and_ends_when_revoked(
    sqlite_db: Database, clock: FakeClock
) -> None:
    auth, tenant = await _local(sqlite_db, clock)
    service = ImpersonationService(sqlite_db, clock, SequentialIdGenerator(8_000), auth)
    owner_id = await auth.create_user("owner@example.com", PASSWORD, Role.OWNER)
    admin_id = await auth.create_user("ops@example.com", PASSWORD, Role.ADMIN)
    viewer_id = await auth.create_user("v@example.com", PASSWORD, Role.VIEWER)
    _, owner = await auth.login("owner@example.com", PASSWORD)
    _, admin = await auth.login("ops@example.com", PASSWORD)

    with pytest.raises(ImpersonationError, match="no active consent"):
        await service.start(admin, tenant, uuid.uuid4())
    with pytest.raises(ImpersonationError, match="administrator"):
        await service.grant(owner, viewer_id, "please look at my issue", 30)
    with pytest.raises(ImpersonationError, match="why"):
        await service.grant(owner, admin_id, "  ", 30)
    with pytest.raises(ImpersonationError, match="minutes"):
        await service.grant(owner, admin_id, "please look at my issue", 24 * 60)

    grant_id = await service.grant(owner, admin_id, "please look at my issue", 30)
    assert [g["active"] for g in await service.list(tenant)] == [True]
    token = await service.start(admin, tenant, grant_id)
    support = await auth.authenticate_token(token)
    assert (
        support is not None
        and support.role is Role.VIEWER
        and support.impersonated_by == admin_id
        and support.user_id == owner_id
    )
    assert not support.can(Permission.TRADE) and "via admin" in support.actor
    with pytest.raises(ImpersonationError, match="cannot grant"):
        await service.grant(support, admin_id, "give me more access", 30)

    other_admin = await auth.create_user("ops2@example.com", PASSWORD, Role.ADMIN)
    _, admin2 = await auth.login("ops2@example.com", PASSWORD)
    assert other_admin != admin_id
    with pytest.raises(ImpersonationError):  # the consent names one operator only
        await service.start(admin2, tenant, grant_id)

    await service.revoke(owner, grant_id)
    assert await auth.authenticate_token(token) is None  # the session dies with the consent
    with pytest.raises(ImpersonationError):
        await service.start(admin, tenant, grant_id)
    with pytest.raises(ImpersonationError, match="unknown"):
        await service.revoke(owner, uuid.uuid4())

    expiring = await service.grant(owner, admin_id, "second look please", 5)
    short = await service.start(admin, tenant, expiring)
    clock.advance(minutes=6)
    assert await auth.authenticate_token(short) is None


# ---- managed identity (JWT) --------------------------------------------------------------------------------------------------------------------
def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Idp:
    """A tiny identity provider: one RSA key, a JWKS document and a token minter."""

    def __init__(self, clock: FakeClock) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.clock = clock
        self.fetches = 0
        numbers = self.key.public_key().public_numbers()
        self.jwks = {
            "keys": [
                {
                    "kty": "RSA",
                    "kid": "k1",
                    "alg": "RS256",
                    "n": _b64(numbers.n.to_bytes(256, "big")),
                    "e": _b64(numbers.e.to_bytes(3, "big")),
                }
            ]
        }

    def client(self) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            self.fetches += 1
            return httpx.Response(200, json=self.jwks)

        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    def mint(
        self, *, alg: str = "RS256", kid: str = "k1", signer: Any = None, **claims: Any
    ) -> str:
        now = self.clock.now().timestamp()
        body = {
            "iss": "https://idp.example",
            "aud": "hnyzon",
            "sub": "user-1",
            "exp": now + 600,
            "email": "u@example.com",
            "tenant_id": str(uuid.UUID(int=77)),
            "role": "trader",
            **claims,
        }
        head = _b64(json.dumps({"alg": alg, "kid": kid, "typ": "JWT"}).encode())
        payload = _b64(json.dumps(body).encode())
        signature = (signer or self.key).sign(
            f"{head}.{payload}".encode(), padding.PKCS1v15(), hashes.SHA256()
        )
        return f"{head}.{payload}.{_b64(signature)}"


def _jwt_auth(idp: Idp, clock: FakeClock, **kw: Any) -> JwtAuth:
    return JwtAuth(
        issuer="https://idp.example",
        audience="hnyzon",
        jwks_url="https://idp.example/jwks",
        clock=clock,
        client=idp.client(),
        **kw,
    )


async def test_a_valid_token_becomes_a_principal_with_tenant_role_and_mfa_claim(
    clock: FakeClock,
) -> None:
    idp = Idp(clock)
    auth = _jwt_auth(idp, clock)
    principal = await auth.authenticate(
        {"authorization": "Bearer " + idp.mint(amr=["pwd", "otp"])}, {}
    )
    assert principal is not None
    assert (
        principal.role is Role.TRADER
        and principal.tenant_id == uuid.UUID(int=77)
        and principal.mfa_verified
    )
    plain = await auth.authenticate({"authorization": "Bearer " + idp.mint()}, {})
    assert plain is not None and not plain.mfa_verified
    assert idp.fetches == 1  # keys are cached


@pytest.mark.parametrize(
    "mutation",
    [
        {"iss": "https://evil.example"},
        {"aud": "someone-else"},
        {"exp": 1},
        {"nbf": 4_000_000_000},
        {"tenant_id": "not-a-uuid"},
    ],
)
async def test_tokens_with_wrong_claims_are_refused(
    clock: FakeClock, mutation: dict[str, Any]
) -> None:
    idp = Idp(clock)
    assert (
        await _jwt_auth(idp, clock).authenticate(
            {"authorization": "Bearer " + idp.mint(**mutation)}, {}
        )
        is None
    )


async def test_forged_unsigned_and_confused_tokens_are_refused(clock: FakeClock) -> None:
    idp = Idp(clock)
    auth = _jwt_auth(idp, clock)
    attacker = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    good = idp.mint()
    head, body, _ = good.split(".")
    for token in (
        idp.mint(signer=attacker),  # signed by someone else
        idp.mint(kid="unknown"),  # a key the provider never published
        f"{_b64(json.dumps({'alg': 'none', 'kid': 'k1'}).encode())}.{body}.",  # alg=none
        f"{_b64(json.dumps({'alg': 'HS256', 'kid': 'k1'}).encode())}.{body}.{_b64(b'x' * 32)}",  # HMAC confusion
        f"{head}.{body}.{_b64(b'tampered')}",
        "garbage",
        "a.b.c",
    ):
        assert await auth.authenticate({"authorization": f"Bearer {token}"}, {}) is None
    assert await auth.authenticate({}, {}) is None
    assert await auth.authenticate({"authorization": "Basic abc"}, {}) is None


async def test_an_unknown_role_gets_the_least_privilege_and_an_unreachable_idp_fails_closed(
    clock: FakeClock,
) -> None:
    idp = Idp(clock)
    auth = _jwt_auth(idp, clock)
    principal = await auth.authenticate(
        {"authorization": "Bearer " + idp.mint(role="superuser")}, {}
    )
    assert principal is not None and principal.role is Role.VIEWER

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    down = JwtAuth(
        issuer="https://idp.example",
        audience="hnyzon",
        jwks_url="https://idp.example/jwks",
        clock=clock,
        client=httpx.AsyncClient(transport=httpx.MockTransport(boom)),
    )
    assert await down.authenticate({"authorization": "Bearer " + idp.mint()}, {}) is None


async def test_an_existing_key_survives_a_provider_outage_but_is_refreshed_when_stale(
    clock: FakeClock,
) -> None:
    idp = Idp(clock)
    state = {"up": True}

    def handler(request: httpx.Request) -> httpx.Response:
        if not state["up"]:
            return httpx.Response(503)
        return httpx.Response(200, json=idp.jwks)

    auth = JwtAuth(
        issuer="https://idp.example",
        audience="hnyzon",
        jwks_url="https://idp.example/jwks",
        clock=clock,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        jwks_ttl=0.0,
    )
    token = idp.mint()
    assert await auth.authenticate({"authorization": f"Bearer {token}"}, {}) is not None
    state["up"] = (
        False  # ttl is 0, so a refresh is attempted, fails, and the cached key is still used
    )
    assert await auth.authenticate({"authorization": f"Bearer {token}"}, {}) is not None


async def test_a_tenant_resolver_overrides_the_claim(clock: FakeClock) -> None:
    idp = Idp(clock)
    mapped = uuid.UUID(int=999)

    async def resolve(claims: dict[str, Any]) -> uuid.UUID | None:
        return mapped if claims["sub"] == "user-1" else None

    auth = _jwt_auth(idp, clock, resolve_tenant=resolve)
    principal = await auth.authenticate({"authorization": "Bearer " + idp.mint()}, {})
    assert principal is not None and principal.tenant_id == mapped
