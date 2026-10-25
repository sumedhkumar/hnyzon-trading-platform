"""Webhook authentication (FR-M2-02, ADR 0006): per-tenant secret, token OR HMAC mode.

* ``token`` mode exists because TradingView alerts cannot sign requests: the secret is sent in a
  header, the query string, or a ``token``/``passphrase`` JSON field and compared in constant time.
* ``hmac`` mode (MQL5 EAs, scripts): ``X-Hnyzon-Signature: sha256=<hex>`` over ``"<timestamp>." + body``
  with ``X-Hnyzon-Timestamp`` (epoch seconds), a +/- replay window and a nonce cache.
Every authentication failure returns the SAME generic 401 so the response cannot be used to probe
which credentials exist; the precise reason goes to logs and metrics only.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from app.core.errors import HnyzonError
from app.core.interfaces import Clock, KeyVault
from app.core.logging import get_logger
from app.platform.db.models import WebhookCredential
from app.platform.db.session import Database
from app.platform.kv import KeyValueStore

log = get_logger(__name__)

_CREDENTIAL = re.compile(r"^whk_([0-9a-f]{32})_([A-Za-z0-9_-]{16,64})$")
HEADER_TOKEN = "x-hnyzon-token"  # noqa: S105 - header name
HEADER_TIMESTAMP = "x-hnyzon-timestamp"
HEADER_SIGNATURE = "x-hnyzon-signature"


class WebhookAuthError(HnyzonError):
    """Always rendered as a generic 401; ``reason`` is internal (logs/metrics only)."""

    code = "unauthorized"
    status = 401

    def __init__(self, reason: str) -> None:
        super().__init__("authentication failed")
        self.reason = reason


class PayloadTooLargeError(HnyzonError):
    code = "payload_too_large"
    status = 413

    def __init__(self, size: int, limit: int) -> None:
        super().__init__(f"request body of {size} bytes exceeds the {limit}-byte limit")
        self.size, self.limit = size, limit


def make_credential_id(tenant_id: uuid.UUID, random_part: str) -> str:
    return f"whk_{tenant_id.hex}_{random_part}"


def tenant_of_credential(credential_id: str) -> uuid.UUID:
    m = _CREDENTIAL.match(credential_id)
    if m is None:
        raise WebhookAuthError("malformed_credential")
    return uuid.UUID(hex=m.group(1))


def sign(secret: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def tokens_match(supplied: str, expected: str) -> bool:
    """Constant-time comparison independent of length (both sides are hashed first)."""
    a = hashlib.sha256(supplied.encode()).digest()
    b = hashlib.sha256(expected.encode()).digest()
    return hmac.compare_digest(a, b)


@dataclass(frozen=True)
class AuthResult:
    tenant_id: uuid.UUID
    credential_id: str
    mode: str
    label: str


def _token_from_body(body: bytes) -> str | None:
    try:
        data: Any = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    if isinstance(data, dict):
        for key in ("token", "passphrase"):
            value = data.get(key)
            if isinstance(value, str) and value:
                return value
    return None


class WebhookAuthenticator:
    def __init__(
        self,
        db: Database,
        vault: KeyVault,
        kv: KeyValueStore,
        clock: Clock,
        *,
        replay_window_seconds: int = 300,
        max_body_bytes: int = 65536,
    ) -> None:
        self._db = db
        self._vault = vault
        self._kv = kv
        self._clock = clock
        self._window = replay_window_seconds
        self._max = max_body_bytes

    async def authenticate(
        self,
        credential_id: str,
        *,
        body: bytes,
        headers: Mapping[str, str],
        query_token: str | None = None,
    ) -> AuthResult:
        if len(body) > self._max:
            raise PayloadTooLargeError(len(body), self._max)
        tenant = tenant_of_credential(credential_id)
        async with self._db.session(tenant) as s:
            row = (
                await s.execute(
                    select(WebhookCredential).where(WebhookCredential.id == credential_id)
                )
            ).scalar_one_or_none()
            if row is None:
                raise WebhookAuthError("unknown_credential")
            if row.revoked_at is not None:
                raise WebhookAuthError("revoked")
            try:
                secret = await self._vault.get_secret(row.secret_ref)
            except KeyError:
                log.error("webhook_secret_missing", credential_id=credential_id)
                raise WebhookAuthError("secret_missing") from None
            lowered = {k.lower(): v for k, v in headers.items()}
            if row.auth_mode == "hmac":
                await self._verify_hmac(credential_id, secret, lowered, body)
            else:
                supplied = lowered.get(HEADER_TOKEN) or query_token or _token_from_body(body)
                if not supplied or not tokens_match(supplied, secret):
                    raise WebhookAuthError("bad_token")
            row.last_used_at = self._clock.now()
            return AuthResult(tenant, credential_id, row.auth_mode, row.label)

    async def _verify_hmac(
        self, credential_id: str, secret: str, headers: Mapping[str, str], body: bytes
    ) -> None:
        ts_raw, sig = headers.get(HEADER_TIMESTAMP), headers.get(HEADER_SIGNATURE)
        if not ts_raw or not sig:
            raise WebhookAuthError("missing_signature")
        try:
            ts = int(ts_raw)
        except ValueError:
            raise WebhookAuthError("bad_timestamp") from None
        if abs(self._clock.now().timestamp() - ts) > self._window:
            raise WebhookAuthError("stale_timestamp")
        if not hmac.compare_digest(sign(secret, ts, body), sig.strip()):
            raise WebhookAuthError("bad_signature")
        fresh = await self._kv.set_if_absent(
            f"wh:nonce:{credential_id}:{sig.strip()}", "1", ttl=self._window * 2
        )
        if not fresh:
            raise WebhookAuthError("replayed")
