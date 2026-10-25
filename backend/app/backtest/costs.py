"""Per-venue cost models (FR-M9-04): commissions, taxes and crypto funding, so replay and paper results are NET of costs.

Every model answers ``fee(price, qty, spec, side, closing)`` for ONE fill and ``round_trip(entry, exit, qty, spec)`` for an
entry+exit pair (long convention: buy the entry, sell the exit). Rates are defaults for a typical retail account and are
configuration, not facts: ``RATES_NOTE`` is shown wherever a result is displayed. Always verify against the broker's current
schedule before trusting a net result - brokers and regulators change these.

* MT5: commission per lot per side (spread/slippage are already in the simulated fill price).
* Bybit linear perpetuals: taker/maker bps of notional per fill; funding is charged per 8h while a position is open.
* Dhan (NSE equity, intraday): brokerage (lower of a flat amount and a percentage) per executed order, STT on the sell side,
  exchange transaction charge, SEBI turnover fee, stamp duty on the buy side, GST on brokerage + exchange + SEBI.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Protocol

from app.core.enums import Side, Venue
from app.core.models import InstrumentSpec

D = Decimal
ZERO = D(0)
BPS = D(10000)
PCT = D(100)
RATES_NOTE = (
    "Cost rates are typical retail defaults, not your broker's contract. Verify them against the current fee schedule, "
    "taxes and exchange charges before relying on net results."
)


def _money(value: Decimal) -> Decimal:
    return value.quantize(D("0.0001"), rounding=ROUND_HALF_UP)


def notional(price: Decimal, qty: Decimal, spec: InstrumentSpec) -> Decimal:
    return price * qty * spec.contract_multiplier


class FeeModel(Protocol):
    @property
    def name(self) -> str: ...

    def fee(
        self, price: Decimal, qty: Decimal, spec: InstrumentSpec, side: Side, closing: bool
    ) -> Decimal: ...

    def round_trip(
        self, entry: Decimal, exit_: Decimal, qty: Decimal, spec: InstrumentSpec
    ) -> Decimal: ...


class _Base:
    name = "base"

    def fee(
        self, price: Decimal, qty: Decimal, spec: InstrumentSpec, side: Side, closing: bool
    ) -> Decimal:
        raise NotImplementedError

    def round_trip(
        self, entry: Decimal, exit_: Decimal, qty: Decimal, spec: InstrumentSpec
    ) -> Decimal:
        return self.fee(entry, qty, spec, Side.BUY, False) + self.fee(
            exit_, qty, spec, Side.SELL, True
        )


@dataclass(frozen=True)
class NoFees(_Base):
    name: str = "none"

    def fee(
        self, price: Decimal, qty: Decimal, spec: InstrumentSpec, side: Side, closing: bool
    ) -> Decimal:
        return ZERO


@dataclass(frozen=True)
class BpsFee(_Base):
    """A flat basis-point fee on notional per fill (the paper broker's historical behaviour)."""

    bps: Decimal = D(2)
    name: str = "bps"

    def fee(
        self, price: Decimal, qty: Decimal, spec: InstrumentSpec, side: Side, closing: bool
    ) -> Decimal:
        return _money(notional(price, qty, spec) * self.bps / BPS)


@dataclass(frozen=True)
class Mt5Fee(_Base):
    """Raw-spread MT5 accounts: a commission per lot per side. Standard accounts set it to 0 (the cost is in the spread)."""

    commission_per_lot_side: Decimal = D("3.5")
    name: str = "mt5"

    def fee(
        self, price: Decimal, qty: Decimal, spec: InstrumentSpec, side: Side, closing: bool
    ) -> Decimal:
        return _money(qty * self.commission_per_lot_side)


@dataclass(frozen=True)
class BybitFee(_Base):
    taker_bps: Decimal = D("5.5")
    maker_bps: Decimal = D(2)
    funding_bps_per_8h: Decimal = D(1)  # positive: longs pay shorts. Market orders are takers.
    name: str = "bybit"

    def fee(
        self, price: Decimal, qty: Decimal, spec: InstrumentSpec, side: Side, closing: bool
    ) -> Decimal:
        return _money(notional(price, qty, spec) * self.taker_bps / BPS)

    def funding(
        self, price: Decimal, qty: Decimal, spec: InstrumentSpec, side: Side, hours_held: Decimal
    ) -> Decimal:
        """Funding paid (+) or received (-) for holding ``qty`` for ``hours_held`` hours (settled every 8h)."""
        periods = (hours_held / D(8)).to_integral_value(rounding=ROUND_FLOOR)
        cost = notional(price, qty, spec) * self.funding_bps_per_8h / BPS * periods
        return _money(cost if side is Side.BUY else -cost)


@dataclass(frozen=True)
class DhanFee(_Base):
    brokerage_flat: Decimal = D(20)
    brokerage_pct: Decimal = D(
        "0.03"
    )  # percent; the LOWER of flat and percentage applies per order
    stt_sell_pct: Decimal = D("0.025")
    exchange_pct: Decimal = D("0.00297")
    sebi_pct: Decimal = D("0.0001")  # INR 10 per crore
    stamp_buy_pct: Decimal = D("0.003")
    gst_pct: Decimal = D(18)
    name: str = "dhan"

    def fee(
        self, price: Decimal, qty: Decimal, spec: InstrumentSpec, side: Side, closing: bool
    ) -> Decimal:
        turnover = notional(price, qty, spec)
        brokerage = min(self.brokerage_flat, turnover * self.brokerage_pct / PCT)
        exchange = turnover * self.exchange_pct / PCT
        sebi = turnover * self.sebi_pct / PCT
        gst = (brokerage + exchange + sebi) * self.gst_pct / PCT
        stt = turnover * self.stt_sell_pct / PCT if side is Side.SELL else ZERO
        stamp = turnover * self.stamp_buy_pct / PCT if side is Side.BUY else ZERO
        return _money(brokerage + exchange + sebi + gst + stt + stamp)


def fee_model_for(venue: Venue) -> FeeModel:
    """The default cost model for a venue (PAPER and YFINANCE carry no real costs of their own)."""
    if venue is Venue.MT5:
        return Mt5Fee()
    if venue is Venue.BYBIT:
        return BybitFee()
    if venue is Venue.DHAN:
        return DhanFee()
    return NoFees()


def baseline_fee_fn(
    model: FeeModel,
) -> Callable[[Decimal, Decimal, Decimal, InstrumentSpec], Decimal]:
    """Adapter for ``BaselineResolver(fee_fn=...)``: (entry, exit, size, spec) -> round-trip fees."""

    def fee_fn(entry: Decimal, exit_: Decimal, size: Decimal, spec: InstrumentSpec) -> Decimal:
        return model.round_trip(entry, exit_, size, spec)

    return fee_fn
