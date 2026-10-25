"""Broker accounts available to the executor, keyed by an opaque broker_account key."""

from __future__ import annotations

from dataclasses import dataclass

from app.brokers.errors import BrokerError
from app.core.enums import Environment, Venue
from app.core.interfaces import Broker


@dataclass(frozen=True)
class BrokerHandle:
    key: str
    broker: Broker
    venue: Venue
    environment: Environment
    account_ref: str  # the masked identity the account MUST report at pre-flight (FR-M7-05)
    label: str = ""


class BrokerRegistry:
    def __init__(self) -> None:
        self._handles: dict[str, BrokerHandle] = {}

    def register(self, handle: BrokerHandle) -> None:
        if handle.key in self._handles:
            raise ValueError(f"broker {handle.key!r} already registered")
        self._handles[handle.key] = handle

    def get(self, key: str) -> BrokerHandle:
        try:
            return self._handles[key]
        except KeyError:
            raise BrokerError(
                f"no broker registered for {key!r}", missing_input=f"broker:{key}"
            ) from None

    def all(self) -> list[BrokerHandle]:
        return list(self._handles.values())
