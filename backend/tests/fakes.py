"""Protocol-conformant fakes reused by every module's offline test suite."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal

from app.core.enums import Environment, OrderState, Venue
from app.core.instruments import InstrumentMaster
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
from tests.builders import T0


class FakeMarketData:
    name = "fake"

    def __init__(self, candles: Sequence[Candle] = (), master: InstrumentMaster | None = None):
        self._candles = list(candles)
        self._master = master or InstrumentMaster.from_yaml()

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> Sequence[Candle]:
        rows = [c for c in self._candles if as_of is None or c.time <= as_of]  # point-in-time
        return rows[-n:]

    async def tick(self, symbol: str, *, as_of: datetime | None = None) -> Tick:
        return Tick(
            instrument=symbol, bid=Decimal("2000.0"), ask=Decimal("2000.3"), time=as_of or T0
        )

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        return self._master.resolve(symbol, Venue.MT5)


class FakeBroker:
    venue = "fake"

    def __init__(self) -> None:
        self.placed: list[OrderIntent] = []
        self._positions: list[Position] = []

    async def place_order(self, intent: OrderIntent) -> Order:
        self.placed.append(intent)
        return Order(
            id=intent.id, tenant_id=intent.tenant_id, intent_id=intent.id,
            instrument=intent.instrument, side=intent.side, qty=intent.qty,
            state=OrderState.ACKED, created_at=T0, updated_at=T0,
        )  # fmt: skip

    async def cancel(self, venue_order_id: str) -> Order:
        raise NotImplementedError

    async def order_by_client_id(self, client_id: str) -> Order | None:
        return None

    async def modify_stops(
        self, position_id: str, sl: Decimal | None, tp: Decimal | None
    ) -> Position:
        raise NotImplementedError

    async def reduce_position(self, position_id: str, qty: Decimal) -> Order:
        raise NotImplementedError

    async def close_position(self, position_id: str) -> Order:
        raise NotImplementedError

    async def quote(self, symbol: str) -> Tick:
        return Tick(instrument=symbol, bid=Decimal("2000.0"), ask=Decimal("2000.3"), time=T0)

    async def positions(self) -> Sequence[Position]:
        return list(self._positions)

    async def orders(self) -> Sequence[Order]:
        return []

    async def account(self) -> AccountState:
        return AccountState(
            account_ref="fake-****0001", venue=Venue.PAPER, environment=Environment.PAPER,
            currency="USD", equity=Decimal(10000), balance=Decimal(10000),
            day_start_balance=Decimal(10000), as_of=T0,
        )  # fmt: skip

    async def close_tagged(self, tag: str) -> Sequence[CloseResult]:
        return [
            CloseResult(position_id=p.id, closed=True) for p in self._positions if tag in p.tags
        ]

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        return InstrumentMaster.from_yaml().resolve(symbol, Venue.MT5)

    async def healthcheck(self) -> HealthStatus:
        return HealthStatus(ok=True, checked_at=T0)


class FakeLLM:
    """Scripted responses; records every request (FR-M3 tests use it in Module 5)."""

    name = "fake-llm"

    def __init__(self, responses: Sequence[str] = ('{"ok": true}',)) -> None:
        self._responses = list(responses)
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        text = self._responses[min(len(self.requests) - 1, len(self._responses) - 1)]
        return LLMResponse(
            text=text, model_id=f"fake-{request.tier}", input_tokens=10, output_tokens=5
        )


class FakeKeyVault:
    def __init__(self) -> None:
        self._secrets: dict[str, str] = {}

    async def get_secret(self, key_ref: str) -> str:
        return self._secrets[key_ref]

    async def put_secret(self, key_ref: str, value: str) -> None:
        self._secrets[key_ref] = value

    async def revoke(self, key_ref: str) -> None:
        self._secrets.pop(key_ref, None)


class FakeNotifier:
    def __init__(self) -> None:
        self.sent: list[Notification] = []

    async def send(self, notification: Notification) -> None:
        self.sent.append(notification)


class ManualFeed:
    """A scriptable quote feed (MarketDataProvider subset) for broker/executor tests."""

    name = "manual"
    execution_grade = True

    def __init__(self, clock: object, master: InstrumentMaster | None = None) -> None:
        self._clock = clock
        self._master = master or InstrumentMaster.from_yaml()
        self._quotes: dict[str, tuple[Decimal, Decimal]] = {}
        self.fail = False
        self.lag = 0.0  # seconds the quote timestamp trails the clock (to simulate stale quotes)

    def set(self, symbol: str, bid: str | Decimal, ask: str | Decimal) -> None:
        self._quotes[symbol] = (Decimal(str(bid)), Decimal(str(ask)))

    async def tick(self, symbol: str, *, as_of: datetime | None = None) -> Tick:
        if self.fail:
            from app.data.errors import ProviderUnavailableError

            raise ProviderUnavailableError("feed down", missing_input="feed")
        bid, ask = self._quotes[symbol]
        stamp = self._clock.now() - timedelta(seconds=self.lag)  # type: ignore[attr-defined]
        return Tick(instrument=symbol, bid=bid, ask=ask, time=stamp)

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> Sequence[Candle]:
        return []

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        return self._master.resolve(symbol, Venue.MT5)
