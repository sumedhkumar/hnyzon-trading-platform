"""FR-M9-04: per-venue cost models, hand-calculated, and their effect on paper results."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.backtest.costs import (
    RATES_NOTE,
    BpsFee,
    BybitFee,
    DhanFee,
    Mt5Fee,
    NoFees,
    baseline_fee_fn,
    fee_model_for,
)
from app.brokers.paper import PaperBroker, PaperConfig
from app.core.clock import FakeClock
from app.core.enums import Side, Venue
from app.core.instruments import InstrumentMaster
from tests.builders import order_intent
from tests.fakes import ManualFeed

D = Decimal
MASTER = InstrumentMaster.from_yaml()
GOLD = MASTER.resolve("XAUUSD", Venue.MT5)
RELIANCE = MASTER.resolve("NSE:RELIANCE", Venue.DHAN)
BTC = MASTER.resolve("BTCUSDT", Venue.BYBIT)


def test_a_flat_bps_fee_and_no_fees() -> None:
    assert BpsFee(D(2)).fee(D(2000), D("0.1"), GOLD, Side.BUY, False) == D(
        "4.0000"
    )  # 2000 * 0.1 * 100 = 20,000 notional
    assert (
        NoFees().fee(D(2000), D(1), GOLD, Side.BUY, False) == 0
        and NoFees().round_trip(D(1), D(2), D(1), GOLD) == 0
    )


def test_mt5_charges_a_commission_per_lot_per_side() -> None:
    model = Mt5Fee()
    assert model.fee(D(2000), D("0.5"), GOLD, Side.BUY, False) == D("1.7500")
    assert model.round_trip(D(2000), D(2010), D("0.5"), GOLD) == D("3.5000")
    assert (
        Mt5Fee(D(0)).round_trip(D(2000), D(2010), D(1), GOLD) == 0
    )  # standard (spread-only) accounts


def test_bybit_charges_taker_fees_and_funding_every_eight_hours() -> None:
    model = BybitFee()
    assert model.fee(D(60000), D("0.1"), BTC, Side.BUY, False) == D("3.3000")  # 6,000 * 5.5 bps
    assert model.round_trip(D(60000), D(61000), D("0.1"), BTC) == D("3.3000") + D("3.3550")
    assert model.funding(D(60000), D("0.1"), BTC, Side.BUY, D(17)) == D(
        "1.2000"
    )  # two settlements * 1 bp * 6,000
    assert model.funding(D(60000), D("0.1"), BTC, Side.SELL, D(17)) == D(
        "-1.2000"
    )  # shorts receive
    assert (
        model.funding(D(60000), D("0.1"), BTC, Side.BUY, D(7)) == 0
    )  # held less than one settlement


def test_dhan_charges_brokerage_stt_exchange_sebi_stamp_and_gst() -> None:
    model = DhanFee()
    buy = model.fee(D(2500), D(100), RELIANCE, Side.BUY, False)
    sell = model.fee(D(2500), D(100), RELIANCE, Side.SELL, True)
    # turnover 250,000: brokerage min(20, 75) = 20; exchange 7.425; SEBI 0.25; GST 18% of those = 4.9815
    assert buy == D("40.1565")  # + stamp duty 7.5 on the buy side
    assert sell == D("95.1565")  # + STT 62.5 on the sell side
    tiny = model.fee(
        D(100), D(10), RELIANCE, Side.BUY, False
    )  # turnover 1,000: percentage brokerage (0.30) is the lower one
    assert tiny == D("0.4202")  # 0.30 + 0.0297 + 0.001 + 18% GST (0.059526) + 0.03 stamp
    assert model.round_trip(D(2500), D(2510), D(100), RELIANCE) == D("135.5992")


def test_the_default_model_per_venue_and_the_honest_note() -> None:
    assert isinstance(fee_model_for(Venue.MT5), Mt5Fee) and isinstance(
        fee_model_for(Venue.BYBIT), BybitFee
    )
    assert isinstance(fee_model_for(Venue.DHAN), DhanFee) and isinstance(
        fee_model_for(Venue.PAPER), NoFees
    )
    assert "Verify" in RATES_NOTE and "not your broker" in RATES_NOTE


def test_the_baseline_adapter_charges_the_round_trip() -> None:
    fn = baseline_fee_fn(Mt5Fee())
    assert fn(D(2000), D(2010), D("0.5"), GOLD) == D("3.5000")


async def test_the_paper_broker_uses_the_model_and_reports_entry_plus_exit_fees(
    clock: FakeClock,
) -> None:
    feed = ManualFeed(clock)
    feed.set("XAUUSD", "2000.00", "2000.30")
    broker = PaperBroker(clock, feed, config=PaperConfig(), fee_fn=Mt5Fee().fee)
    order = await broker.place_order(order_intent(qty=D("0.5"), sl=D("1990"), tp=D("2030")))
    assert (await broker.account()).balance == D(10000) - D(
        "1.75"
    )  # the entry commission, not the 2 bps default
    pid = order.position_id
    assert pid is not None
    feed.set("XAUUSD", "2012.00", "2012.30")
    await broker.close_position(pid)
    info = await broker.close_info(pid)
    assert info is not None and info.fees == D("3.5000")  # R-multiples must carry BOTH commissions
    assert (await broker.account()).balance == D(10000) + info.pnl - D("3.5000")


async def test_a_partial_close_carries_its_share_of_the_entry_fee(clock: FakeClock) -> None:
    feed = ManualFeed(clock)
    feed.set("XAUUSD", "2000.00", "2000.30")
    broker = PaperBroker(clock, feed, config=PaperConfig(), fee_fn=Mt5Fee().fee)
    order = await broker.place_order(order_intent(qty=D("1.0"), sl=D("1990"), tp=D("2030")))
    assert order.position_id is not None
    await broker.reduce_position(order.position_id, D("0.25"))
    first = broker.closed_trades()[-1]
    assert first.fees == D("0.875") + D("0.25") * D(
        "3.5"
    )  # a quarter of the 3.50 entry commission + the 0.875 exit commission
    await broker.close_position(order.position_id)
    last = broker.closed_trades()[-1]
    assert last.fees == D("2.625") + D("0.75") * D("3.5")  # the remaining three quarters


@pytest.mark.parametrize("model", [BpsFee(), Mt5Fee(), BybitFee(), DhanFee()])
def test_fees_never_go_negative_and_scale_with_size(model: object) -> None:
    spec = {"bps": GOLD, "mt5": GOLD, "bybit": BTC, "dhan": RELIANCE}[model.name]  # type: ignore[attr-defined]
    small = model.fee(D(100), D(1), spec, Side.BUY, False)  # type: ignore[attr-defined]
    big = model.fee(D(100), D(100), spec, Side.BUY, False)  # type: ignore[attr-defined]
    assert 0 <= small <= big
