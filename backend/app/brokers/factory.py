"""Build a broker adapter from a venue, an environment and the vault references of its credentials.

The credentials themselves never pass through here: adapters read them from the vault at call time (``VaultCredentials``).
Required secrets per venue (vault key -> meaning):

* Bybit: ``api_key``, ``api_secret`` (trade-only; a key that can withdraw is refused at link time)
* Dhan:  ``client_id``, ``access_token`` (Dhan's market-data provider reads the fixed keys ``dhan:client_id`` / ``dhan:access_token``)
* MT5:   ``login`` (account number), ``password`` (master/trade password), ``server``; the adapter logs the LOCAL terminal in with them
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

from app.brokers.base import NIL, VaultCredentials
from app.brokers.errors import BrokerError
from app.core.enums import Environment, Venue
from app.core.instruments import InstrumentMaster
from app.core.interfaces import Broker, Clock, KeyVault

REQUIRED_FIELDS: dict[Venue, tuple[str, ...]] = {
    Venue.BYBIT: ("api_key", "api_secret"),
    Venue.DHAN: ("client_id", "access_token"),
    Venue.MT5: ("login", "password", "server"),
}
BrokerFactory = Callable[[Venue, Environment, uuid.UUID, dict[str, str]], Broker]


def account_key(venue: Venue, account_id: uuid.UUID) -> str:
    """The registry key of a linked account (the tail of a uuid7 is the random part)."""
    return f"{venue.value}-{account_id.hex[-8:]}"


def vault_refs(venue: Venue, account_id: uuid.UUID) -> dict[str, str]:
    """Where each credential field of one linked account lives in the vault."""
    if venue is Venue.DHAN:
        return {"client_id": "dhan:client_id", "access_token": "dhan:access_token"}
    return {name: f"broker:{account_id}:{name}" for name in REQUIRED_FIELDS[venue]}


def default_factory(
    clock: Clock, vault: KeyVault, master: InstrumentMaster, *, mt5_terminal_path: str | None = None
) -> BrokerFactory:
    def build(
        venue: Venue, environment: Environment, tenant_id: uuid.UUID, refs: dict[str, str]
    ) -> Broker:
        credentials = VaultCredentials(vault, refs)
        if venue is Venue.BYBIT:
            from app.brokers.bybit import MAINNET, TESTNET, BybitBroker

            return BybitBroker(
                clock, credentials, environment=environment, tenant_id=tenant_id, master=master,
                base_url=TESTNET if environment is Environment.DEMO else MAINNET,
            )  # fmt: skip
        if venue is Venue.DHAN:
            from app.brokers.dhan import LIVE_URL, SANDBOX_URL, DhanBroker
            from app.data.providers.dhan import DhanProvider

            return DhanBroker(
                clock,
                credentials,
                DhanProvider(clock, vault, master=master),
                environment=environment,
                tenant_id=tenant_id,
                base_url=SANDBOX_URL if environment is Environment.DEMO else LIVE_URL,
            )
        if venue is Venue.MT5:
            from app.brokers.mt5 import Mt5Broker

            return Mt5Broker(
                clock, environment=environment, master=master, tenant_id=tenant_id,
                credentials=credentials, terminal_path=mt5_terminal_path,
            )  # fmt: skip
        raise BrokerError(f"no adapter for venue {venue.value}", missing_input="venue")

    _ = NIL
    return build
