"""PRD section 9, Phase 0 exit criterion: "All 3 venues place a paper/test order from one OrderIntent; sizing matches hand calculations".

Two proofs, both offline: (1) the risk engine's size for each venue equals an independent hand calculation, written out below; (2) the SAME
engine-sized order, built once per venue, is placed through each real adapter against its fixture venue (plus the paper broker) and comes back
filled, tagged as ours and carrying its stops - the broker conformance suite then pins every other behaviour.
"""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal

import pytest

from app.core.clock import FakeClock
from app.core.enums import OrderState, Side
from app.risk.engine import assess
from tests.risk_rig import bybit_btc, dhan_nifty, dhan_reliance, limits, mt5_gold
from tests.test_broker_conformance import FACTORIES

D = Decimal


def round_down(value: Decimal, step: str) -> Decimal:
    return (value / D(step)).to_integral_value(rounding=ROUND_DOWN) * D(step)


def test_hand_calculation_gold_on_mt5() -> None:
    # equity 10,000 x 1% = 100 at risk. Stop = 1.5 x ATR(5.5) = 8.25 below 2000 = 1991.75; target = 2 x stop distance.
    # 1 lot = 100 oz, so one lot loses 100 x 8.25 = 825 at the stop: 100 / 825 = 0.1212 lots, rounded DOWN to the 0.01 step = 0.12.
    decision = assess(mt5_gold(), limits("XAUUSD"))
    stop = D("1.5") * D("5.5")
    per_lot = D(100) * stop
    expected = round_down(D(100) / per_lot, "0.01")
    assert decision.size == expected == D("0.12")
    assert decision.sl == D(2000) - stop == D("1991.75") and decision.tp == D(2000) + 2 * stop
    assert decision.risk_amount == expected * per_lot == D("99.00")


def test_hand_calculation_reliance_on_dhan() -> None:
    # equity 1,000,000 INR x 1% = 10,000. Stop = 1.5 x ATR(12) = 18 below 2900.10 = 2882.10. Shares = 10,000 / 18 = 555.5 -> 555 whole shares.
    decision = assess(dhan_reliance(), limits("NSE:RELIANCE"))
    stop = D("1.5") * D(12)
    expected = round_down(D(10_000) / stop, "1")
    assert decision.size == expected == D(555)
    assert decision.sl == D("2900.10") - stop and decision.risk_amount == expected * stop == D(
        "9990.0"
    )


def test_hand_calculation_bitcoin_on_bybit() -> None:
    # equity 10,000 USDT x 1% = 100. Stop = 1.5 x ATR(200) = 300 below 80,000. Quantity = 100 / 300 = 0.3333 -> 0.333 at the 0.001 step.
    decision = assess(bybit_btc(), limits("BTCUSDT"))
    stop = D("1.5") * D(200)
    expected = round_down(D(100) / stop, "0.001")
    assert decision.size == expected == D("0.333")
    assert decision.sl == D(80_000) - stop and decision.risk_amount == expected * stop


def test_hand_calculation_nifty_future_is_limited_to_whole_lots() -> None:
    # equity 2,000,000 x 1% = 20,000. Stop = 1.5 x ATR(120) = 180. One lot (75 units) risks 75 x 180 = 13,500, so 20,000 / 13,500 = 1.48 -> 1 lot.
    decision = assess(dhan_nifty(), limits("NSE:NIFTY-FUT"))
    per_lot = D(75) * D(180)
    assert decision.size == round_down(D(20_000) / per_lot, "1") == D(1)
    assert decision.risk_amount == per_lot == D("13500")


@pytest.mark.parametrize("venue", sorted(FACTORIES))
async def test_one_order_intent_is_placed_through_every_venue_adapter(
    venue: str, clock: FakeClock
) -> None:
    harness = await FACTORIES[venue](clock)
    intent = await harness.intent(Side.BUY)
    order = await harness.broker.place_order(intent)
    assert order.state in (OrderState.FILLED, OrderState.PARTIAL) and order.filled_qty > 0
    (position,) = await harness.broker.positions()
    assert position.system_tagged and position.sl is not None and position.tp is not None
    again = await harness.broker.place_order(
        intent
    )  # the same intent twice never doubles the position
    assert (
        again.client_order_id == order.client_order_id
        and len(await harness.broker.positions()) == 1
    )
    close = getattr(harness.broker, "aclose", None)
    if close is not None:
        await close()
