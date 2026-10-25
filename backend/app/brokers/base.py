"""Shared plumbing for real broker adapters: credentials, masking, error classification, money formatting.

Safety rules every adapter follows (and the conformance suite checks):

* a failure BEFORE the request left the machine is ``BrokerUnavailable`` (provably nothing was placed);
* a failure AFTER an order-affecting request was sent without a clear answer is ``UnknownOutcome``
  (never retried blindly - the executor resolves it by client order id);
* the venue answering "no" is ``BrokerRejected``; credentials/permissions problems are ``BrokerAuthError``;
* secrets never appear in exception messages, ``repr`` or logs.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Protocol

import httpx

from app.brokers.errors import BrokerAuthError, BrokerError, BrokerUnavailable, UnknownOutcome
from app.core.interfaces import KeyVault

NIL = uuid.UUID(int=0)
KnownPositions = Callable[[], Awaitable[set[str]]]
"""Venue position ids this system opened (from position_record) - a fallback attribution source for venues
that lose order history (e.g. Dhan CNC holdings overnight)."""
KNOWN_TAG = "hnyzon:known"


class Credentials(Protocol):
    async def get(self) -> dict[str, str]: ...


class StaticCredentials:
    """For tests and the smoke scripts. repr hides the values."""

    def __init__(self, **values: str) -> None:
        self._values = values

    async def get(self) -> dict[str, str]:
        return dict(self._values)

    def __repr__(self) -> str:
        return f"StaticCredentials(keys={sorted(self._values)})"


class VaultCredentials:
    """Reads named secrets from the key vault at call time (FR-M7-12) - nothing is cached in the adapter."""

    def __init__(self, vault: KeyVault, refs: dict[str, str]) -> None:
        self._vault, self._refs = vault, refs

    async def get(self) -> dict[str, str]:
        try:
            return {name: await self._vault.get_secret(ref) for name, ref in self._refs.items()}
        except Exception as exc:
            raise BrokerAuthError("broker credentials are missing from the key vault") from exc

    def __repr__(self) -> str:
        return f"VaultCredentials(refs={sorted(self._refs)})"


def mask_account(prefix: str, raw: str) -> str:
    tail = raw[-4:] if len(raw) >= 4 else raw
    return f"{prefix}-****{tail}"


def stable_uuid(*parts: object) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, "hnyzon:" + ":".join(str(p) for p in parts))


def plain(value: Decimal) -> str:
    """Decimal -> plain string for venue payloads (no exponent, no trailing zeros)."""
    text = format(value.normalize(), "f")
    return text


_NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def classify_transport(exc: Exception, *, order_affecting: bool) -> BrokerError:
    """Map an httpx failure to the safety classes above."""
    if isinstance(exc, _NEVER_SENT):
        return BrokerUnavailable("the broker could not be reached")
    if order_affecting:
        return UnknownOutcome("the connection failed after the order was sent; outcome unknown")
    return BrokerUnavailable("the broker did not answer")
