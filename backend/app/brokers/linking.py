"""Linking a broker account (FR-M7-12): verify the credentials, the account identity and the environment BEFORE
the account can be used, and refuse anything that could move money out.

* Bybit exposes the key's permissions -> a key that can WITHDRAW is refused outright.
* Dhan and MT5 cannot be introspected: the Dhan API has no payout endpoint; an MT5 terminal login is an investor or
  trader password. Both require an explicit trade-only attestation from the user, which is recorded in the audit log.
* The environment (PAPER / DEMO / LIVE) is read from the account itself and must equal what the user declared.
* LIVE needs a separate explicit acknowledgement; the executor additionally requires the live-execution flags.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from app.brokers.errors import BrokerAuthError, EnvironmentMismatchError
from app.brokers.registry import BrokerHandle, BrokerRegistry
from app.core.enums import Environment, Venue
from app.core.interfaces import Broker

Record = Callable[[str, dict[str, object]], Awaitable[None]]
INTROSPECTABLE = {Venue.BYBIT}


@runtime_checkable
class Verifiable(Protocol):
    async def verify_credentials(self) -> str:
        """Raise BrokerAuthError for an unsafe/unusable key; return the masked account reference."""
        ...


@dataclass(frozen=True)
class LinkResult:
    handle: BrokerHandle
    warnings: tuple[str, ...]


async def link_broker(
    registry: BrokerRegistry,
    key: str,
    broker: Broker,
    venue: Venue,
    environment: Environment,
    *,
    label: str = "",
    attest_trade_only: bool = False,
    live_acknowledged: bool = False,
    record: Record | None = None,
) -> LinkResult:
    warnings: list[str] = []
    if environment is Environment.LIVE and not live_acknowledged:
        raise BrokerAuthError(
            "linking a LIVE account needs an explicit acknowledgement that real money is at risk"
        )
    if venue not in INTROSPECTABLE and not attest_trade_only:
        raise BrokerAuthError(
            f"{venue.value} credentials cannot be inspected: confirm they cannot withdraw funds (trade-only access)"
        )
    if not isinstance(broker, Verifiable):
        raise BrokerAuthError(f"{venue.value} adapter cannot verify credentials")
    account_ref = await broker.verify_credentials()
    account = await broker.account()
    if account.environment is not environment:
        raise EnvironmentMismatchError(
            f"the account is {account.environment.value} but {environment.value} was declared",
            missing_input="link_environment",
        )
    if account.account_ref != account_ref:
        raise BrokerAuthError(
            "the broker reports two different account identities; refusing to link"
        )
    extra = getattr(broker, "link_warnings", None)
    if extra is not None:
        warnings.extend(await extra())
    if venue is Venue.DHAN:
        warnings.append("Dhan order APIs need a whitelisted static IP; orders fail until it is set")
    handle = BrokerHandle(key, broker, venue, environment, account_ref, label)
    registry.register(handle)
    if record is not None:
        await record(
            "broker.link",
            {
                "key": key,
                "venue": venue.value,
                "environment": environment.value,
                "account": account_ref,
                "attested_trade_only": attest_trade_only and venue not in INTROSPECTABLE,
            },
        )
    return LinkResult(handle, tuple(warnings))
