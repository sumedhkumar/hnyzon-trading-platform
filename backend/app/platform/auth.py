"""Authentication, roles and MFA (FR-M11-01, FR-M11-03).

Three interchangeable providers behind ``AuthProvider``:

* ``NoAuth``  - development and the deterministic demo: everyone is the owner of the default tenant. Refused when real money is possible.
* ``LocalAuth`` - self-host: e-mail + password (scrypt) + optional TOTP, server-side revocable sessions in a ``HttpOnly; SameSite=Strict``
  cookie, lock-out after repeated failures.
* ``JwtAuth`` - managed identity (Clerk / Auth0 / Supabase): verifies an RS256 JWT against the provider's JWKS (issuer, audience, expiry,
  key id), maps claims to tenant and role. Only RS256 is accepted (no ``none``, no HMAC key confusion).

Roles (``owner``, ``trader``, ``viewer``, ``admin``) map to permissions in ``ROLE_PERMISSIONS``; a few permissions additionally need a
session that completed MFA (``MFA_REQUIRED``) - going live above all. Authorisation of routes lives in ``app/api/security.py``.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import hmac
import json
import secrets
import struct
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol
from urllib.parse import quote

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from sqlalchemy import delete, select, update

from app.core.errors import HnyzonError
from app.core.interfaces import Clock, IdGenerator
from app.platform import audit
from app.platform.db.models import AppUser, AuthSessionRow, ImpersonationGrantRow
from app.platform.db.session import Database

NO_AUTH_USER_ID = uuid.UUID(int=1)
SESSION_COOKIE = "hnyzon_session"
SESSION_TTL = timedelta(hours=12)
MAX_FAILED_LOGINS = 5
LOCKOUT = timedelta(minutes=15)
TOTP_STEP = 30


class AuthError(HnyzonError):
    code = "unauthorized"
    status = 401


class ForbiddenError(HnyzonError):
    code = "forbidden"
    status = 403


class Role(StrEnum):
    OWNER = "owner"
    TRADER = "trader"
    VIEWER = "viewer"
    ADMIN = "admin"


class Permission(StrEnum):
    READ = "read"
    TRADE = "trade"  # confirm/reject a decision, close/modify positions, run the AI desk, reconcile
    STRATEGY_WRITE = "strategy.write"
    PROMOTE_LIVE = "strategy.promote_live"
    KILL_SWITCH_ENGAGE = "kill_switch.engage"
    KILL_SWITCH_RELEASE = "kill_switch.release"
    LIMITS_WRITE = "limits.write"
    SECRETS_WRITE = "secrets.write"
    BROKERS_WRITE = "brokers.write"
    NOTIFY_WRITE = "notifications.write"
    SKILLS_WRITE = "skills.write"
    RESEARCH_RUN = "research.run"
    AUDIT_READ = "audit.read"
    DATA_EXPORT = "data.export"
    DATA_ERASE = "data.erase"
    USERS_MANAGE = "users.manage"
    COMPLIANCE_ACCEPT = "compliance.accept"
    ADMIN_CONSOLE = "admin.console"


_ALL = frozenset(Permission)
_TRADER = frozenset(
    {
        Permission.READ, Permission.TRADE, Permission.STRATEGY_WRITE, Permission.KILL_SWITCH_ENGAGE, Permission.NOTIFY_WRITE,
        Permission.SKILLS_WRITE, Permission.RESEARCH_RUN,
    }
)  # fmt: skip
ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.OWNER: _ALL - {Permission.ADMIN_CONSOLE},
    Role.TRADER: _TRADER,
    Role.VIEWER: frozenset({Permission.READ}),
    # an operator of the platform: sees health and can act as a tenant only through consented impersonation; no trading or key powers of its own
    Role.ADMIN: frozenset({Permission.READ, Permission.ADMIN_CONSOLE, Permission.AUDIT_READ}),
}
# Going live, erasing data and managing users need a session that proved possession of the second factor. Day-to-day safety actions
# (engaging OR releasing the kill switch, linking paper brokers, changing limits) must never be locked behind a device the user may not have to hand.
MFA_REQUIRED: frozenset[Permission] = frozenset(
    {Permission.PROMOTE_LIVE, Permission.DATA_ERASE, Permission.USERS_MANAGE}
)


@dataclass(frozen=True)
class Principal:
    user_id: uuid.UUID
    tenant_id: uuid.UUID
    email: str
    role: Role
    mfa_verified: bool
    session_id: uuid.UUID | None = None
    impersonated_by: uuid.UUID | None = None

    def can(self, permission: Permission) -> bool:
        return permission in ROLE_PERMISSIONS[self.role]

    @property
    def actor(self) -> str:
        """Audit identity. A user id, never an e-mail: the append-only log must not hold personal data that erasure could not remove."""
        base = "user:owner" if self.user_id == NO_AUTH_USER_ID else f"user:{self.user_id}"
        return f"{base} (via admin:{self.impersonated_by})" if self.impersonated_by else base


def check_permission(principal: Principal, permission: Permission) -> None:
    """Raise ``ForbiddenError`` unless the role grants the permission (and, where required, the session completed MFA)."""
    if not principal.can(permission):
        raise ForbiddenError(
            f"your role ({principal.role.value}) may not do this",
            missing_input=f"permission:{permission.value}",
        )
    if permission in MFA_REQUIRED and not principal.mfa_verified:
        raise ForbiddenError(
            "this action needs a session that completed multi-factor authentication: enable it under Settings > Account",
            missing_input="mfa",
        )


class AuthProvider(Protocol):
    name: str

    async def authenticate(
        self, headers: dict[str, str], cookies: dict[str, str]
    ) -> Principal | None: ...


class NoAuth:
    """Everyone is the owner of the default tenant. Only for localhost development and the demo."""

    name = "none"

    def __init__(self, tenant_id: uuid.UUID) -> None:
        self._principal = Principal(
            uuid.UUID(int=1), tenant_id, "owner@localhost", Role.OWNER, True
        )

    async def authenticate(
        self, headers: dict[str, str], cookies: dict[str, str]
    ) -> Principal | None:
        return self._principal


# ---- passwords and TOTP ------------------------------------------------------------------------------------------------
@functools.cache
def _decoy_hash() -> str:
    return hash_password(secrets.token_urlsafe(16))


def _verify_decoy(password: str) -> bool:
    return verify_password(password, _decoy_hash())


def hash_password(password: str, *, n: int = 2**14) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=n, r=8, p=1, dklen=32)
    return f"scrypt${n}$8$1${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, expected = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(
            password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32
        )
        return hmac.compare_digest(digest, base64.b64decode(expected))
    except (ValueError, TypeError):
        return False


def new_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def totp_code(secret: str, step: int, digits: int = 6) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    mac = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = mac[-1] & 0x0F
    value = (struct.unpack(">I", mac[offset : offset + 4])[0] & 0x7FFFFFFF) % 10**digits
    return f"{value:0{digits}d}"


def verify_totp(
    secret: str, code: str, now: datetime, *, last_step: int = 0, window: int = 1
) -> int | None:
    """Return the matching time step (so the caller can refuse a replay of it) or None."""
    if not (code.isdigit() and len(code) == 6):
        return None
    current = int(now.timestamp()) // TOTP_STEP
    for step in range(current - window, current + window + 1):
        if step > last_step and hmac.compare_digest(totp_code(secret, step), code):
            return step
    return None


def otpauth_uri(secret: str, email: str, issuer: str = "Hnyzon") -> str:
    return f"otpauth://totp/{quote(issuer)}:{quote(email)}?secret={secret}&issuer={quote(issuer)}&period={TOTP_STEP}&digits=6"


# ---- local accounts ------------------------------------------------------------------------------------------------------
class LocalAuth:
    """Single-tenant self-host accounts. Users and sessions are rows; a session can be revoked at any time."""

    name = "local"

    def __init__(
        self,
        db: Database,
        clock: Clock,
        ids: IdGenerator,
        tenant_id: uuid.UUID,
        *,
        secure_cookie: bool = False,
    ) -> None:
        self._db, self._clock, self._ids, self._tenant = db, clock, ids, tenant_id
        self.secure_cookie = secure_cookie

    async def user_count(self) -> int:
        async with self._db.session(self._tenant) as s:
            return len((await s.execute(select(AppUser.id))).scalars().all())

    async def create_user(self, email: str, password: str, role: Role = Role.OWNER) -> uuid.UUID:
        email = email.strip().lower()
        if "@" not in email or len(password) < 12:
            raise AuthError("a valid e-mail and a password of at least 12 characters are required")
        async with self._db.session(self._tenant) as s:
            if (
                await s.execute(select(AppUser.id).where(AppUser.email == email))
            ).scalar_one_or_none() is not None:
                raise AuthError("an account with this e-mail already exists")
            user = AppUser(id=self._ids.new_id(), tenant_id=self._tenant, email=email, role=role.value, created_at=self._clock.now(),
                           password_hash=await asyncio.to_thread(hash_password, password), mfa_enabled=False, failed_logins=0, totp_last_step=0)  # fmt: skip
            s.add(user)
        await audit.append(
            self._db,
            self._tenant,
            self._clock,
            self._ids,
            actor="system:auth",
            action="user.create",
            target=str(user.id),
            after={"role": role.value},
        )
        return user.id

    async def login(
        self, email: str, password: str, code: str | None = None, *, ip: str = ""
    ) -> tuple[str, Principal]:
        email = email.strip().lower()
        now = self._clock.now()
        async with self._db.session(self._tenant) as s:
            user = (
                await s.execute(select(AppUser).where(AppUser.email == email))
            ).scalar_one_or_none()
            # the same message for every failure: the endpoint must not reveal which accounts exist
            generic = AuthError("e-mail, password or code is not correct")
            if user is None or user.password_hash is None:
                # a missing account costs the same work as a real check, so timing does not reveal which accounts exist
                await asyncio.to_thread(_verify_decoy, password)
                raise generic
            if user.locked_until is not None and user.locked_until > now:
                raise AuthError("too many failed attempts: try again later")
            ok = await asyncio.to_thread(verify_password, password, user.password_hash)
            step: int | None = None
            if ok and user.mfa_enabled and user.totp_secret:
                step = verify_totp(
                    user.totp_secret, code or "", now, last_step=user.totp_last_step or 0
                )
                ok = step is not None
            if not ok:
                user.failed_logins = (user.failed_logins or 0) + 1
                if user.failed_logins >= MAX_FAILED_LOGINS:
                    user.locked_until, user.failed_logins = now + LOCKOUT, 0
                failed = True
            else:
                failed = False
                user.failed_logins, user.locked_until = 0, None
                if step is not None:
                    user.totp_last_step = step
                uid, role, mail, mfa = user.id, Role(user.role), user.email, bool(user.mfa_enabled)
        if failed:
            await audit.append(
                self._db,
                self._tenant,
                self._clock,
                self._ids,
                actor="system:auth",
                action="login.failed",
                target=_hash(email)[:16],  # enough to correlate attempts, not an address
                after={"ip": ip},
            )
            raise generic
        token = secrets.token_urlsafe(32)
        session_id = self._ids.new_id()
        async with self._db.session(self._tenant) as s:
            s.add(
                AuthSessionRow(
                    id=session_id,
                    tenant_id=self._tenant,
                    user_id=uid,
                    token_hash=_hash(token),
                    mfa_verified=mfa,
                    created_at=now,
                    expires_at=now + SESSION_TTL,
                )
            )
        await audit.append(
            self._db,
            self._tenant,
            self._clock,
            self._ids,
            actor=f"user:{uid}",
            action="login",
            target=str(session_id),
            after={"mfa": mfa, "ip": ip},
        )
        return token, Principal(uid, self._tenant, mail, role, mfa, session_id)

    async def authenticate(
        self, headers: dict[str, str], cookies: dict[str, str]
    ) -> Principal | None:
        token = cookies.get(SESSION_COOKIE)
        if not token and headers.get("authorization", "").lower().startswith("bearer "):
            token = headers["authorization"][7:].strip()
        return await self.authenticate_token(token) if token else None

    async def authenticate_token(self, token: str) -> Principal | None:
        now = self._clock.now()
        async with self._db.session(self._tenant) as s:
            row = (
                await s.execute(
                    select(AuthSessionRow).where(AuthSessionRow.token_hash == _hash(token))
                )
            ).scalar_one_or_none()
            if row is None or row.revoked_at is not None or row.expires_at <= now:
                return None
            user = (
                await s.execute(select(AppUser).where(AppUser.id == row.user_id))
            ).scalar_one_or_none()
            if user is None:
                return None
            role = Role(user.role)
            if row.impersonated_by is not None:
                # a support session lives only while the consent that created it does, and can never do more than look
                grant = (
                    await s.execute(
                        select(ImpersonationGrantRow).where(
                            ImpersonationGrantRow.id == row.grant_id
                        )
                    )
                ).scalar_one_or_none()
                if grant is None or grant.revoked_at is not None or grant.expires_at <= now:
                    return None
                role = Role.VIEWER
            return Principal(
                user.id,
                self._tenant,
                user.email,
                role,
                bool(row.mfa_verified),
                row.id,
                row.impersonated_by,
            )

    async def create_support_session(
        self, user_id: uuid.UUID, operator_id: uuid.UUID, grant_id: uuid.UUID, expires_at: datetime
    ) -> str:
        """A read-only session as ``user_id`` for the operator named in a consent grant; ends when the grant does."""
        token = secrets.token_urlsafe(32)
        now = self._clock.now()
        async with self._db.session(self._tenant) as s:
            s.add(
                AuthSessionRow(
                    id=self._ids.new_id(), tenant_id=self._tenant, user_id=user_id, token_hash=_hash(token),
                    mfa_verified=False, created_at=now, expires_at=min(expires_at, now + SESSION_TTL),
                    impersonated_by=operator_id, grant_id=grant_id,
                )
            )  # fmt: skip
        return token

    async def logout(self, token: str) -> None:
        async with self._db.session(self._tenant) as s:
            await s.execute(
                update(AuthSessionRow)
                .where(
                    AuthSessionRow.token_hash == _hash(token), AuthSessionRow.revoked_at.is_(None)
                )
                .values(revoked_at=self._clock.now())
            )

    async def revoke_user_sessions(self, user_id: uuid.UUID) -> None:
        async with self._db.session(self._tenant) as s:
            await s.execute(
                update(AuthSessionRow)
                .where(AuthSessionRow.user_id == user_id, AuthSessionRow.revoked_at.is_(None))
                .values(revoked_at=self._clock.now())
            )

    async def list_users(self) -> list[dict[str, Any]]:
        async with self._db.session(self._tenant) as s:
            rows = (await s.execute(select(AppUser).order_by(AppUser.created_at))).scalars().all()
        return [
            {"id": str(u.id), "email": u.email, "role": u.role, "mfa_enabled": bool(u.mfa_enabled), "created_at": u.created_at.isoformat(), "locked": bool(u.locked_until and u.locked_until > self._clock.now())}
            for u in rows
        ]  # fmt: skip

    async def set_role(self, user_id: uuid.UUID, role: Role, *, actor: str) -> None:
        async with self._db.session(self._tenant) as s:
            user = (
                await s.execute(select(AppUser).where(AppUser.id == user_id))
            ).scalar_one_or_none()
            if user is None:
                raise AuthError("unknown user")
            if user.role == Role.OWNER.value and role is not Role.OWNER:
                owners = (
                    (await s.execute(select(AppUser.id).where(AppUser.role == Role.OWNER.value)))
                    .scalars()
                    .all()
                )
                if len(owners) <= 1:
                    raise ForbiddenError("an account needs at least one owner")
            before, user.role = user.role, role.value
        await self.revoke_user_sessions(
            user_id
        )  # a changed role takes effect at the next sign-in, never half-way through a session
        await audit.append(
            self._db,
            self._tenant,
            self._clock,
            self._ids,
            actor=actor,
            action="user.role",
            target=str(user_id),
            before={"role": before},
            after={"role": role.value},
        )

    async def delete_user(self, user_id: uuid.UUID, *, actor: str) -> None:
        async with self._db.session(self._tenant) as s:
            user = (
                await s.execute(select(AppUser).where(AppUser.id == user_id))
            ).scalar_one_or_none()
            if user is None:
                raise AuthError("unknown user")
            if user.role == Role.OWNER.value:
                owners = (
                    (await s.execute(select(AppUser.id).where(AppUser.role == Role.OWNER.value)))
                    .scalars()
                    .all()
                )
                if len(owners) <= 1:
                    raise ForbiddenError("an account needs at least one owner")
            await s.execute(delete(AuthSessionRow).where(AuthSessionRow.user_id == user_id))
            await s.execute(delete(AppUser).where(AppUser.id == user_id))
        await audit.append(
            self._db,
            self._tenant,
            self._clock,
            self._ids,
            actor=actor,
            action="user.delete",
            target=str(user_id),
        )

    async def begin_mfa(self, user_id: uuid.UUID) -> tuple[str, str]:
        """Create a TOTP secret (not active until confirmed). Returns (secret, otpauth URI)."""
        secret = new_totp_secret()
        async with self._db.session(self._tenant) as s:
            user = (await s.execute(select(AppUser).where(AppUser.id == user_id))).scalar_one()
            if user.mfa_enabled:  # enrolling must never be a way to switch the second factor off
                raise AuthError("two-factor sign-in is already on for this account")
            user.totp_secret = secret
            email = user.email
        return secret, otpauth_uri(secret, email)

    async def confirm_mfa(
        self, user_id: uuid.UUID, code: str, session_id: uuid.UUID | None = None
    ) -> bool:
        now = self._clock.now()
        async with self._db.session(self._tenant) as s:
            user = (await s.execute(select(AppUser).where(AppUser.id == user_id))).scalar_one()
            step = (
                verify_totp(user.totp_secret or "", code, now, last_step=user.totp_last_step or 0)
                if user.totp_secret
                else None
            )
            if step is None:
                return False
            user.mfa_enabled, user.totp_last_step = True, step
            if (
                session_id is not None
            ):  # the session that proved possession of the device is now an MFA session
                await s.execute(
                    update(AuthSessionRow)
                    .where(AuthSessionRow.id == session_id)
                    .values(mfa_verified=True)
                )
        await audit.append(
            self._db,
            self._tenant,
            self._clock,
            self._ids,
            actor=f"user:{user_id}",
            action="mfa.enabled",
            target=str(user_id),
        )
        return True

    async def mfa_enabled(self, user_id: uuid.UUID) -> bool:
        async with self._db.session(self._tenant) as s:
            return bool(
                (
                    await s.execute(select(AppUser.mfa_enabled).where(AppUser.id == user_id))
                ).scalar_one_or_none()
            )


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ---- managed identity (JWT / JWKS) -------------------------------------------------------------------------------------------
def _b64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class JwtAuth:
    """Verify an RS256 access token from a managed identity provider and map it to a ``Principal``."""

    name = "jwt"

    def __init__(
        self, *, issuer: str, audience: str, jwks_url: str, clock: Clock, client: httpx.AsyncClient | None = None,
        tenant_claim: str = "tenant_id", role_claim: str = "role", leeway: int = 30, jwks_ttl: float = 600.0,
        resolve_tenant: Callable[[dict[str, Any]], Awaitable[uuid.UUID | None]] | None = None,
    ) -> None:  # fmt: skip
        self._issuer, self._audience, self._url, self._clock = issuer, audience, jwks_url, clock
        self._client = client or httpx.AsyncClient(timeout=5.0)
        self._tenant_claim, self._role_claim, self._leeway, self._ttl = (
            tenant_claim,
            role_claim,
            leeway,
            jwks_ttl,
        )
        self._resolve_tenant = resolve_tenant
        self._keys: dict[str, rsa.RSAPublicKey] = {}
        self._fetched = 0.0

    async def _refresh(self) -> None:
        response = await self._client.get(self._url)
        response.raise_for_status()
        keys: dict[str, rsa.RSAPublicKey] = {}
        for jwk in response.json().get("keys", []):
            if jwk.get("kty") == "RSA" and jwk.get("kid"):
                numbers = rsa.RSAPublicNumbers(
                    int.from_bytes(_b64url(jwk["e"]), "big"),
                    int.from_bytes(_b64url(jwk["n"]), "big"),
                )
                keys[jwk["kid"]] = numbers.public_key()
        self._keys, self._fetched = keys, time.monotonic()

    async def _key(self, kid: str) -> rsa.RSAPublicKey | None:
        if kid not in self._keys or time.monotonic() - self._fetched > self._ttl:
            try:
                await self._refresh()
            except (httpx.HTTPError, ValueError):
                if kid not in self._keys:
                    return None  # cannot fetch keys and the key is unknown: fail closed
        return self._keys.get(kid)

    async def verify(self, token: str) -> dict[str, Any] | None:
        try:
            head_b64, body_b64, sig_b64 = token.split(".")
            header = json.loads(_b64url(head_b64))
            claims = json.loads(_b64url(body_b64))
            signature = _b64url(sig_b64)
        except (ValueError, json.JSONDecodeError):
            return None
        if not isinstance(header, dict) or not isinstance(claims, dict):
            return None
        if header.get("alg") != "RS256" or not isinstance(
            header.get("kid"), str
        ):  # never "none", never HS256 with a public key
            return None
        key = await self._key(header["kid"])
        if key is None:
            return None
        try:
            key.verify(
                signature, f"{head_b64}.{body_b64}".encode(), padding.PKCS1v15(), hashes.SHA256()
            )
        except InvalidSignature:
            return None
        now = self._clock.now().timestamp()
        aud = claims.get("aud")
        audiences = aud if isinstance(aud, list) else [aud]
        if claims.get("iss") != self._issuer or self._audience not in audiences:
            return None
        if not isinstance(claims.get("exp"), int | float) or claims["exp"] + self._leeway < now:
            return None
        if isinstance(claims.get("nbf"), int | float) and claims["nbf"] - self._leeway > now:
            return None
        return claims

    async def authenticate(
        self, headers: dict[str, str], cookies: dict[str, str]
    ) -> Principal | None:
        auth = headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return None
        claims = await self.verify(auth[7:].strip())
        if claims is None:
            return None
        tenant = await self._resolve_tenant(claims) if self._resolve_tenant else None
        if tenant is None:
            raw = claims.get(self._tenant_claim)
            try:
                tenant = uuid.UUID(str(raw))
            except ValueError:
                return None
        try:
            role = Role(str(claims.get(self._role_claim, "viewer")))
        except ValueError:
            role = (
                Role.VIEWER
            )  # an unknown role gets the least privilege, never an error that reveals the mapping
        amr = claims.get("amr") or []
        mfa = bool(claims.get("mfa")) or any(
            m in ("mfa", "otp", "totp", "hwk", "swk")
            for m in (amr if isinstance(amr, list) else [amr])
        )
        sub = claims.get("sub")
        if (
            not isinstance(sub, str) or not sub
        ):  # without a subject every token would be the same person
            return None
        return Principal(
            uuid.uuid5(uuid.NAMESPACE_URL, f"{self._issuer}|{sub}"),
            tenant,
            str(claims.get("email", sub)),
            role,
            mfa,
        )
