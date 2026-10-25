"""Plug-in boundaries (principle 5). Core depends only on these Protocols, never on SDKs."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable
from uuid import UUID

from app.core.models import (
    AccountState,
    Candle,
    InstrumentSpec,
    Order,
    OrderIntent,
    Position,
)
from app.core.models.ops import (
    CloseResult,
    HealthStatus,
    LLMRequest,
    LLMResponse,
    Notification,
    Tick,
)


@runtime_checkable
class Clock(Protocol):
    def now(self) -> datetime:
        """Timezone-aware UTC 'now'. All time in the system flows through this (replay needs it)."""
        ...


@runtime_checkable
class IdGenerator(Protocol):
    def new_id(self) -> UUID: ...


@runtime_checkable
class MarketDataProvider(Protocol):
    """FR-M1-01. ``as_of`` enforces point-in-time data for backtests (FR-M9-03)."""

    name: str

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> Sequence[Candle]: ...

    async def tick(self, symbol: str, *, as_of: datetime | None = None) -> Tick: ...

    async def instrument_spec(self, symbol: str) -> InstrumentSpec: ...


@runtime_checkable
class Broker(Protocol):
    """FR-M7-01. Receives ABSOLUTE quantities; sizing is done by the risk engine."""

    venue: str

    async def place_order(self, intent: OrderIntent) -> Order: ...

    async def cancel(self, venue_order_id: str) -> Order: ...

    async def order_by_client_id(self, client_id: str) -> Order | None:
        """Look an order up by the idempotency key we sent. The ONLY safe way to resolve an UNKNOWN outcome."""
        ...

    async def modify_stops(
        self, position_id: str, sl: Decimal | None, tp: Decimal | None
    ) -> Position: ...

    async def reduce_position(self, position_id: str, qty: Decimal) -> Order: ...

    async def close_position(self, position_id: str) -> Order: ...

    async def quote(self, symbol: str) -> Tick: ...

    async def positions(self) -> Sequence[Position]: ...

    async def orders(self) -> Sequence[Order]: ...

    async def account(self) -> AccountState: ...

    async def close_tagged(self, tag: str) -> Sequence[CloseResult]:
        """Close positions carrying ``tag``; the wildcard ``"*"`` means every SYSTEM-tagged position."""
        ...

    async def instrument_spec(self, symbol: str) -> InstrumentSpec: ...

    async def healthcheck(self) -> HealthStatus: ...


@runtime_checkable
class LLMProvider(Protocol):
    """FR-M3-01: provider-agnostic, two tiers."""

    name: str

    async def complete(self, request: LLMRequest) -> LLMResponse: ...


@runtime_checkable
class KeyVault(Protocol):
    """FR-M7-12 / FR-M11-04: secrets fetched at call time, never logged."""

    async def get_secret(self, key_ref: str) -> str: ...

    async def put_secret(self, key_ref: str, value: str) -> None: ...

    async def revoke(self, key_ref: str) -> None: ...


@runtime_checkable
class LiveGate(Protocol):
    """FR-M11-08: the reasons real-money trading is not allowed for this tenant and venue (empty = allowed). Asked by the strategy
    lifecycle when a strategy is promoted and by the executor before every live order."""

    async def live_blockers(self, tenant_id: UUID, venue: str) -> list[str]: ...


@runtime_checkable
class Notifier(Protocol):
    async def send(self, notification: Notification) -> None: ...
