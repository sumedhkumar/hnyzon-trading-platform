"""Paper broker (FR-M7-13, FR-M9-06): the reference implementation of the ``Broker`` protocol.

Simulates fills from the live (or replayed) quote with spread, adverse slippage, fees, partial fills,
SL/TP triggers and a margin check. It is deterministic given its feed, clock and seed, and it implements
exactly the same interface and the same failure semantics (idempotent client ids, unknown outcomes) as the
real adapters, so adapter conformance tests are written once and run against every broker.

P&L uses the same convention as position sizing:  pnl = price_move / tick_size * tick_value * qty.
Test-support: ``inject_fault`` makes the NEXT call fail in a chosen way (see ``Fault``).
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from app.brokers.errors import BrokerRejected, BrokerUnavailable, UnknownOutcome
from app.brokers.history import CloseInfo
from app.core.enums import Environment, OrderState, Side, Venue
from app.core.instruments import InstrumentMaster
from app.core.interfaces import Clock, MarketDataProvider
from app.core.models import AccountState, InstrumentSpec, Order, OrderIntent, Position
from app.core.models.ops import CloseResult, HealthStatus, Tick
from app.core.tags import is_system_tag, venue_client_id
from app.risk.sizing import floor_to

D = Decimal
ZERO = D(0)
HUNDRED = D(100)
FeeFn = Callable[[Decimal, Decimal, InstrumentSpec, Side, bool], Decimal]


class Fault(StrEnum):
    UNAVAILABLE_BEFORE_SEND = "unavailable_before_send"  # request never reached the venue
    UNKNOWN_AFTER_SEND = "unknown_after_send"  # order IS placed but the reply is lost
    REJECT = "reject"  # venue refuses


@dataclass
class PaperConfig:
    starting_balance: Decimal = D(10000)
    currency: str = "USD"
    fee_bps: Decimal = D(2)  # per fill, on notional
    slippage_ticks: Decimal = D(1)  # adverse, per fill
    max_fill_fraction: Decimal = D(
        1
    )  # <1 => partial fills; the remainder fills on the next process()
    account_ref: str = "paper-****0001"
    environment: Environment = Environment.PAPER


@dataclass
class _Pos:
    id: str
    instrument: str
    side: Side
    qty: Decimal
    entry: Decimal
    sl: Decimal | None
    tp: Decimal | None
    opened_at: object
    tags: tuple[str, ...]
    order_id: str
    min_price: Decimal
    max_price: Decimal
    entry_fees: Decimal = ZERO  # opening fees still attributable to the open quantity


@dataclass(frozen=True)
class ClosedTrade:
    position_id: str
    order_id: str
    instrument: str
    side: Side
    qty: Decimal
    entry: Decimal
    exit: Decimal
    pnl: Decimal  # gross, before fees
    fees: Decimal  # the closing fee PLUS the share of the opening fees that belongs to the closed quantity
    reason: str  # sl | tp | manual | kill_switch | reduce
    mae: Decimal  # worst unrealised P&L seen (<= 0)
    mfe: Decimal  # best unrealised P&L seen (>= 0)
    closed_at: object
    tags: tuple[str, ...] = field(default=())


@dataclass
class _Ord:
    order: Order
    intent: OrderIntent
    remaining: Decimal


class PaperBroker:
    venue = "paper"

    def __init__(
        self,
        clock: Clock,
        feed: MarketDataProvider,
        master: InstrumentMaster | None = None,
        *,
        config: PaperConfig | None = None,
        spec_venue: Venue = Venue.MT5,
        seed: int = 1,
        fee_fn: FeeFn | None = None,
    ) -> None:
        self._clock = clock
        self._feed = feed
        self._fee_fn = (
            fee_fn  # per-venue cost model (price, qty, spec, side, closing); default: flat bps
        )
        self._master = master or InstrumentMaster.from_yaml()
        self.config = config or PaperConfig()
        self._spec_venue = spec_venue
        self._rng = random.Random(seed)  # noqa: S311 - deterministic simulation, not security
        self._balance = self.config.starting_balance
        self._day_start = self.config.starting_balance
        self._realized_today = ZERO
        self._fees_paid = ZERO
        self._orders: dict[str, _Ord] = {}
        self._by_client: dict[str, str] = {}
        self._positions: dict[str, _Pos] = {}
        self._closed: list[ClosedTrade] = []
        self._seq = 0
        self._fault: Fault | None = None
        self.calls: list[str] = []  # audit of order-affecting calls (tests assert exactly-once)

    def set_feed(self, feed: MarketDataProvider) -> None:
        """Point the simulation at another quote source (the replay engine's stepped feed)."""
        self._feed = feed

    # ---- test support ---------------------------------------------------------------------------
    def inject_fault(self, fault: Fault | None) -> None:
        self._fault = fault

    def closed_trades(self) -> list[ClosedTrade]:
        return list(self._closed)

    def new_day(self) -> None:
        self._day_start, self._realized_today = self._balance, ZERO

    def _next(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq:06d}"

    def _spec(self, symbol: str) -> InstrumentSpec:
        return self._master.resolve(symbol, self._spec_venue)

    # ---- pricing --------------------------------------------------------------------------------
    @staticmethod
    def _pnl(
        side: Side, entry: Decimal, exit_: Decimal, qty: Decimal, spec: InstrumentSpec
    ) -> Decimal:
        move = exit_ - entry if side is Side.BUY else entry - exit_
        return move / spec.tick_size * spec.tick_value * qty

    def _fee(
        self, price: Decimal, qty: Decimal, spec: InstrumentSpec, side: Side, closing: bool
    ) -> Decimal:
        if self._fee_fn is not None:
            return self._fee_fn(price, qty, spec, side, closing)
        return price * qty * spec.contract_multiplier * self.config.fee_bps / D(10000)

    async def _fill_price(self, side: Side, spec: InstrumentSpec) -> Decimal:
        tick = await self._feed.tick(spec.canonical)
        slip = spec.tick_size * self.config.slippage_ticks
        return tick.ask + slip if side is Side.BUY else tick.bid - slip

    def _used_margin(self) -> Decimal:
        total = ZERO
        for p in self._positions.values():
            spec = self._spec(p.instrument)
            if spec.margin_per_unit is not None:
                total += p.qty * spec.margin_per_unit
        return total

    # ---- Broker protocol ------------------------------------------------------------------------
    async def place_order(self, intent: OrderIntent) -> Order:
        self.calls.append("place_order")
        fault, self._fault = self._fault, None
        if fault is Fault.UNAVAILABLE_BEFORE_SEND:
            raise BrokerUnavailable("paper broker unreachable (injected)")
        if fault is Fault.REJECT:
            raise BrokerRejected("trading_disabled")
        order = await self._accept(intent)
        if fault is Fault.UNKNOWN_AFTER_SEND:
            raise UnknownOutcome("connection lost after the order was sent (injected)")
        return order

    async def _accept(self, intent: OrderIntent) -> Order:
        client_id = venue_client_id(intent.idempotency_key, "paper")
        existing = self._by_client.get(client_id)
        if existing is not None:  # idempotent: a re-send never creates a second order
            return self._orders[existing].order
        if intent.environment is not Environment.PAPER:
            raise BrokerRejected("environment_mismatch")
        spec = self._spec(intent.instrument)
        if (
            intent.qty < spec.min_qty
            or intent.qty > spec.max_qty
            or intent.qty != floor_to(intent.qty, spec.lot_step)
        ):
            raise BrokerRejected("invalid_quantity")
        price = await self._fill_price(intent.side, spec)
        if not self._stops_valid(intent.side, price, intent.sl, intent.tp, spec):
            raise BrokerRejected("invalid_stops")
        if spec.margin_per_unit is not None:
            free = self._equity_estimate() - self._used_margin()
            if intent.qty * spec.margin_per_unit > free:
                raise BrokerRejected("insufficient_margin")

        now = self._clock.now()
        order_id = self._next("PO")
        first = floor_to(intent.qty * self.config.max_fill_fraction, spec.lot_step)
        fill_qty = first if first >= spec.min_qty else intent.qty
        position_id = self._open_position(intent, spec, price, fill_qty, order_id)
        state = OrderState.FILLED if fill_qty == intent.qty else OrderState.PARTIAL
        order = Order(
            id=intent.id, tenant_id=intent.tenant_id, intent_id=intent.id, venue_order_id=order_id,
            instrument=intent.instrument, side=intent.side, qty=intent.qty, filled_qty=fill_qty,
            state=state, client_order_id=client_id, avg_fill_price=price, position_id=position_id,
            created_at=now, updated_at=now,
        )  # fmt: skip
        self._orders[order_id] = _Ord(order, intent, intent.qty - fill_qty)
        self._by_client[client_id] = order_id
        return order

    def _equity_estimate(self) -> Decimal:
        return (
            self._balance
        )  # margin checks use balance; floating P&L is excluded on purpose (conservative)

    @staticmethod
    def _stops_valid(
        side: Side, price: Decimal, sl: Decimal, tp: Decimal | None, spec: InstrumentSpec
    ) -> bool:
        if side is Side.BUY:
            return sl < price and (tp is None or tp > price)
        return sl > price and (tp is None or tp < price)

    def _open_position(
        self, intent: OrderIntent, spec: InstrumentSpec, price: Decimal, qty: Decimal, order_id: str
    ) -> str:
        pid = self._next("PP")
        self._positions[pid] = _Pos(
            id=pid, instrument=intent.instrument, side=intent.side, qty=qty, entry=price, sl=intent.sl,
            tp=intent.tp, opened_at=self._clock.now(), tags=intent.tags, order_id=order_id,
            min_price=price, max_price=price,
        )  # fmt: skip
        opening = self._fee(price, qty, spec, intent.side, False)
        self._positions[pid].entry_fees = opening
        self._charge(opening)
        return pid

    def _charge(self, fee: Decimal) -> None:
        self._balance -= fee
        self._fees_paid += fee

    async def cancel(self, venue_order_id: str) -> Order:
        self.calls.append("cancel")
        rec = self._orders.get(venue_order_id)
        if rec is None:
            raise BrokerRejected("unknown_order")
        if rec.order.state is OrderState.FILLED:
            raise BrokerRejected("already_filled")
        rec.remaining = ZERO
        rec.order = rec.order.model_copy(
            update={"state": OrderState.CANCELLED, "updated_at": self._clock.now()}
        )
        return rec.order

    async def order_by_client_id(self, client_id: str) -> Order | None:
        order_id = self._by_client.get(client_id)
        return None if order_id is None else self._orders[order_id].order

    async def quote(self, symbol: str) -> Tick:
        return await self._feed.tick(symbol)

    async def positions(self) -> Sequence[Position]:
        out: list[Position] = []
        for p in self._positions.values():
            spec = self._spec(p.instrument)
            tick = await self._feed.tick(p.instrument)
            mark = tick.bid if p.side is Side.BUY else tick.ask
            out.append(self._view(p, spec, self._pnl(p.side, p.entry, mark, p.qty, spec)))
        return out

    def _view(self, p: _Pos, spec: InstrumentSpec, upnl: Decimal) -> Position:
        return Position(
            id=p.id, instrument=p.instrument, venue=Venue.PAPER, side=p.side, qty=p.qty, entry_price=p.entry,
            sl=p.sl, tp=p.tp, unrealized_pnl=upnl, opened_at=p.opened_at, tags=p.tags,
        )  # fmt: skip

    async def orders(self) -> Sequence[Order]:
        return [
            r.order
            for r in self._orders.values()
            if r.order.state in (OrderState.PARTIAL, OrderState.ACKED)
        ]

    async def account(self) -> AccountState:
        floating = ZERO
        for pos in await self.positions():
            floating += pos.unrealized_pnl
        equity = self._balance + floating
        return AccountState(
            account_ref=self.config.account_ref, venue=Venue.PAPER, environment=self.config.environment,
            currency=self.config.currency, equity=equity, balance=self._balance,
            day_start_balance=self._day_start, realized_pnl_today=self._realized_today, floating_pnl=floating,
            free_margin=equity - self._used_margin(), as_of=self._clock.now(),
        )  # fmt: skip

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        return self._spec(symbol)

    async def healthcheck(self) -> HealthStatus:
        return HealthStatus(ok=True, detail="paper broker", checked_at=self._clock.now())

    # ---- position handling ----------------------------------------------------------------------
    async def modify_stops(
        self, position_id: str, sl: Decimal | None, tp: Decimal | None
    ) -> Position:
        self.calls.append("modify_stops")
        pos = self._positions.get(position_id)
        if pos is None:
            raise BrokerRejected("unknown_position")
        spec = self._spec(pos.instrument)
        tick = await self._feed.tick(pos.instrument)
        price = tick.bid if pos.side is Side.BUY else tick.ask
        new_sl, new_tp = (pos.sl if sl is None else sl), (pos.tp if tp is None else tp)
        if new_sl is not None and not self._stops_valid(pos.side, price, new_sl, new_tp, spec):
            raise BrokerRejected("invalid_stops")
        pos.sl, pos.tp = new_sl, new_tp
        return self._view(pos, spec, self._pnl(pos.side, pos.entry, price, pos.qty, spec))

    async def reduce_position(self, position_id: str, qty: Decimal) -> Order:
        self.calls.append("reduce_position")
        pos = self._positions.get(position_id)
        if pos is None:
            raise BrokerRejected("unknown_position")
        spec = self._spec(pos.instrument)
        if qty <= 0 or qty >= pos.qty or qty != floor_to(qty, spec.lot_step) or qty < spec.min_qty:
            raise BrokerRejected("invalid_quantity")
        return await self._close(pos, qty, "reduce")

    async def close_position(self, position_id: str) -> Order:
        self.calls.append("close_position")
        pos = self._positions.get(position_id)
        if pos is None:
            raise BrokerRejected("unknown_position")
        return await self._close(pos, pos.qty, "manual")

    async def close_info(
        self, venue_position_id: str, since: datetime | None = None
    ) -> CloseInfo | None:
        """HistorySource: how a position ended (aggregates partial reductions), for outcome sync."""
        trades = [t for t in self._closed if t.position_id == venue_position_id]
        if not trades:
            return None
        return CloseInfo(
            price=trades[-1].exit, pnl=sum((t.pnl for t in trades), ZERO), fees=sum((t.fees for t in trades), ZERO),
            reason=trades[-1].reason, closed_at=trades[-1].closed_at,  # type: ignore[arg-type]
            mae=min(t.mae for t in trades), mfe=max(t.mfe for t in trades),
        )  # fmt: skip

    async def close_tagged(self, tag: str) -> Sequence[CloseResult]:
        self.calls.append("close_tagged")
        results: list[CloseResult] = []
        for pos in [
            p
            for p in self._positions.values()
            if tag in p.tags or (tag == "*" and any(is_system_tag(t) for t in p.tags))
        ]:
            try:
                await self._close(pos, pos.qty, "kill_switch")
                results.append(CloseResult(position_id=pos.id, closed=True))
            except Exception as exc:  # report per position, never abort the sweep
                results.append(
                    CloseResult(position_id=pos.id, closed=False, error=type(exc).__name__)
                )
        return results

    async def _close(
        self, pos: _Pos, qty: Decimal, reason: str, at: Decimal | None = None
    ) -> Order:
        spec = self._spec(pos.instrument)
        tick = await self._feed.tick(pos.instrument)
        slip = spec.tick_size * self.config.slippage_ticks
        if at is not None:
            price = at
        else:
            price = tick.bid - slip if pos.side is Side.BUY else tick.ask + slip
        pnl = self._pnl(pos.side, pos.entry, price, qty, spec)
        fee = self._fee(price, qty, spec, Side.SELL if pos.side is Side.BUY else Side.BUY, True)
        share = pos.entry_fees * min(qty, pos.qty) / pos.qty if pos.qty > 0 else ZERO
        pos.entry_fees -= share
        self._balance += pnl
        self._realized_today += pnl
        self._charge(fee)
        mae, mfe = self._excursions(pos, spec, qty)
        self._closed.append(
            ClosedTrade(
                position_id=pos.id,
                order_id=pos.order_id,
                instrument=pos.instrument,
                side=pos.side,
                qty=qty,
                entry=pos.entry,
                exit=price,
                pnl=pnl,
                fees=fee + share,
                reason=reason,
                mae=mae,
                mfe=mfe,
                closed_at=self._clock.now(),
                tags=pos.tags,
            )
        )
        if qty >= pos.qty:
            del self._positions[pos.id]
        else:
            pos.qty -= qty
        now = self._clock.now()
        close_side = Side.SELL if pos.side is Side.BUY else Side.BUY
        return Order(
            id=uuid.uuid5(uuid.NAMESPACE_URL, f"paper-close:{pos.id}:{self._seq}:{qty}"),
            tenant_id=uuid.UUID(int=0), intent_id=uuid.UUID(int=0), venue_order_id=self._next("PO"),
            instrument=pos.instrument, side=close_side, qty=qty, filled_qty=qty, state=OrderState.FILLED,
            avg_fill_price=price, position_id=pos.id, created_at=now, updated_at=now,
        )  # fmt: skip

    def _excursions(self, pos: _Pos, spec: InstrumentSpec, qty: Decimal) -> tuple[Decimal, Decimal]:
        worst = pos.min_price if pos.side is Side.BUY else pos.max_price
        best = pos.max_price if pos.side is Side.BUY else pos.min_price
        mae = min(ZERO, self._pnl(pos.side, pos.entry, worst, qty, spec))
        mfe = max(ZERO, self._pnl(pos.side, pos.entry, best, qty, spec))
        return mae, mfe

    async def process(self) -> list[ClosedTrade]:
        """Advance the simulation one step: fill partial remainders, trigger SL/TP, track excursions.

        Call after the feed moved (the executor/reconciler loop does; tests call it explicitly)."""
        before = len(self._closed)
        for rec in list(self._orders.values()):
            if rec.remaining > 0 and rec.order.state is OrderState.PARTIAL:
                await self._fill_remainder(rec)
        for pos in list(self._positions.values()):
            tick = await self._feed.tick(pos.instrument)
            mark = tick.bid if pos.side is Side.BUY else tick.ask
            pos.min_price, pos.max_price = min(pos.min_price, mark), max(pos.max_price, mark)
            hit = self._triggered(pos, mark)
            if hit is not None:
                reason, level = hit
                price = level
                if (
                    reason == "sl"
                ):  # a gap through the stop fills at the (worse) market price, not at the level
                    price = min(level, mark) if pos.side is Side.BUY else max(level, mark)
                await self._close(pos, pos.qty, reason, at=price)
        return self._closed[before:]

    @staticmethod
    def _triggered(pos: _Pos, mark: Decimal) -> tuple[str, Decimal] | None:
        if pos.side is Side.BUY:
            if pos.sl is not None and mark <= pos.sl:
                return "sl", pos.sl
            if pos.tp is not None and mark >= pos.tp:
                return "tp", pos.tp
        else:
            if pos.sl is not None and mark >= pos.sl:
                return "sl", pos.sl
            if pos.tp is not None and mark <= pos.tp:
                return "tp", pos.tp
        return None

    async def _fill_remainder(self, rec: _Ord) -> None:
        spec = self._spec(rec.intent.instrument)
        price = await self._fill_price(rec.intent.side, spec)
        qty = rec.remaining
        position = next(
            (p for p in self._positions.values() if p.order_id == rec.order.venue_order_id), None
        )
        if position is None:  # the first slice was stopped out: nothing left to add to
            rec.remaining = ZERO
            rec.order = rec.order.model_copy(
                update={"state": OrderState.CANCELLED, "updated_at": self._clock.now()}
            )
            return
        total = position.qty + qty
        position.entry = (position.entry * position.qty + price * qty) / total
        position.qty = total
        extra = self._fee(price, qty, spec, position.side, False)
        position.entry_fees += extra
        self._charge(extra)
        rec.remaining = ZERO
        rec.order = rec.order.model_copy(
            update={
                "state": OrderState.FILLED,
                "filled_qty": rec.order.qty,
                "avg_fill_price": position.entry,
                "updated_at": self._clock.now(),
            }
        )
