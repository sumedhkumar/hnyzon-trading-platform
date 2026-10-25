"""One adapter-agnostic handle per venue so the SAME conformance suite runs against Paper, Bybit, Dhan, MT5."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal

from app.core.enums import Environment, Side, Venue
from app.core.interfaces import Broker
from app.core.models import OrderIntent
from app.core.tags import strategy_tag
from tests.builders import order_intent

D = Decimal
STRATEGY = uuid.UUID("abcdef01-2345-6789-abcd-ef0123456789")
TENANT = uuid.UUID(int=77)


@dataclass
class Harness:
    name: str
    broker: Broker
    venue: Venue
    environment: Environment
    instrument: str
    qty: Decimal  # a valid size, splittable into two valid parts
    reduce_qty: Decimal
    bad_qty: Decimal  # violates min/step
    sl_distance: Decimal
    tp_distance: Decimal
    move: Callable[[str, str], None]  # market moves AND the venue fires stops
    manual_position: Callable[
        [], Awaitable[None]
    ]  # a position the user opened by hand (no system tag)
    refuse: Callable[[bool], None]  # connection refused (nothing reaches the venue)
    lose_next_response: Callable[
        [], None
    ]  # the next write is applied, but its answer never arrives
    contacts: Callable[[], int]  # how many requests/calls reached the venue so far
    process: Callable[[], Awaitable[None]]  # let the simulated venue evaluate its stops
    secrets: list[str] = field(default_factory=list)
    _n: int = 0

    async def intent(self, side: Side = Side.BUY, **kw: object) -> OrderIntent:
        self._n += 1
        tick = await self.broker.quote(self.instrument)
        price = tick.ask if side is Side.BUY else tick.bid
        sign = 1 if side is Side.BUY else -1
        base: dict[str, object] = dict(
            id=uuid.UUID(int=900_000 + self._n), tenant_id=TENANT, strategy_id=STRATEGY,
            decision_id=uuid.UUID(int=800_000 + self._n), idempotency_key=f"dec-conformance-{self.name}-{self._n:04d}",
            instrument=self.instrument, venue=self.venue, environment=self.environment, side=side,
            qty=self.qty, sl=price - sign * self.sl_distance, tp=price + sign * self.tp_distance,
            tags=(strategy_tag(STRATEGY),),
        )  # fmt: skip
        return order_intent(**{**base, **kw})
