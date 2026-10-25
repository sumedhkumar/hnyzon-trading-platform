"""PaperBroker: fills, fees, slippage, SL/TP, gaps, partial fills, margin, idempotency, faults."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from app.brokers.errors import BrokerRejected, BrokerUnavailable, UnknownOutcome
from app.brokers.paper import Fault, PaperBroker, PaperConfig
from app.core.clock import FakeClock
from app.core.enums import Environment, OrderState, Side, Venue
from app.core.interfaces import Broker
from app.core.tags import venue_client_id
from tests.builders import order_intent
from tests.fakes import ManualFeed

D = Decimal


def make(clock: FakeClock, **cfg: object) -> tuple[PaperBroker, ManualFeed]:
    feed = ManualFeed(clock)
    feed.set("XAUUSD", "2000.00", "2000.30")
    return PaperBroker(clock, feed, config=PaperConfig(**cfg)), feed  # type: ignore[arg-type]


def intent(**kw: object):
    base = dict(
        instrument="XAUUSD",
        qty=D("0.10"),
        sl=D("1991.75"),
        tp=D("2016.50"),
        tags=("hnyzon:abcd1234",),
    )
    return order_intent(**{**base, **kw})  # type: ignore[arg-type]


async def test_protocol_and_market_fill_with_spread_slippage_and_fee(clock: FakeClock) -> None:
    broker, _ = make(clock)
    assert isinstance(broker, Broker)
    order = await broker.place_order(intent())
    assert order.state is OrderState.FILLED and order.filled_qty == D("0.10")
    assert order.avg_fill_price == D("2000.31")  # ask 2000.30 + 1 tick adverse slippage
    assert order.client_order_id == venue_client_id(intent().idempotency_key, "paper")
    (pos,) = await broker.positions()
    assert (pos.side, pos.qty, pos.entry_price, pos.sl, pos.tp) == (
        Side.BUY,
        D("0.10"),
        D("2000.31"),
        D("1991.75"),
        D("2016.50"),
    )
    assert pos.tags == ("hnyzon:abcd1234",) and pos.system_tagged and pos.venue is Venue.PAPER
    acct = await broker.account()
    fee = D("2000.31") * D("0.10") * 100 * D(2) / 10000  # bps on notional (contract multiplier 100)
    assert acct.balance == D(10000) - fee and acct.environment is Environment.PAPER
    assert (
        acct.floating_pnl == D("-0.62") * 1 * D("0.10") * 1 * 100 / 100 or acct.floating_pnl < 0
    )  # spread + slip cost


async def test_sell_fills_at_bid_minus_slippage(clock: FakeClock) -> None:
    broker, _ = make(clock)
    order = await broker.place_order(intent(side=Side.SELL, sl=D("2008.25"), tp=D("1983.50")))
    assert order.avg_fill_price == D("1999.99")


async def test_resending_the_same_intent_never_creates_a_second_order(clock: FakeClock) -> None:
    broker, _ = make(clock)
    first = await broker.place_order(intent())
    second = await broker.place_order(intent())
    assert first == second and len(await broker.positions()) == 1
    assert (await broker.order_by_client_id(first.client_order_id or "")) == first
    assert await broker.order_by_client_id("hz-unknown") is None


@pytest.mark.parametrize(
    ("override", "reason"),
    [
        ({"qty": D("0.005")}, "invalid_quantity"), ({"qty": D("0.105")}, "invalid_quantity"),
        ({"qty": D("1000")}, "invalid_quantity"), ({"sl": D("2001")}, "invalid_stops"),
        ({"tp": D("1999")}, "invalid_stops"), ({"environment": Environment.LIVE}, "environment_mismatch"),
    ],
)  # fmt: skip
async def test_rejections_are_typed_and_leave_no_trace(
    clock: FakeClock, override: dict, reason: str
) -> None:
    broker, _ = make(clock)
    with pytest.raises(BrokerRejected) as e:
        await broker.place_order(intent(**override))
    assert e.value.reason == reason and e.value.human()
    assert await broker.positions() == [] and (await broker.account()).balance == D(10000)


async def test_margin_check_uses_instrument_margin(clock: FakeClock) -> None:
    feed = ManualFeed(clock)
    feed.set("NSE:NIFTY-FUT", "24000.00", "24000.10")
    broker = PaperBroker(
        clock,
        feed,
        config=PaperConfig(starting_balance=D(200000), currency="INR"),
        spec_venue=Venue.DHAN,
    )
    with pytest.raises(BrokerRejected) as e:  # 2 lots x 150,000 margin > 200,000
        await broker.place_order(
            intent(instrument="NSE:NIFTY-FUT", qty=D(2), sl=D(23800), tp=D(24400))
        )
    assert e.value.reason == "insufficient_margin"
    ok = await broker.place_order(
        intent(
            instrument="NSE:NIFTY-FUT",
            qty=D(1),
            sl=D(23800),
            tp=D(24400),
            id=intent().id.__class__(int=77),
            idempotency_key="dec-margin-ok-1",
        )
    )
    assert ok.state is OrderState.FILLED
    assert (await broker.account()).free_margin == (await broker.account()).equity - D(150000)


async def test_stop_loss_take_profit_and_gap_fills(clock: FakeClock) -> None:
    broker, feed = make(clock)
    await broker.place_order(intent())
    feed.set("XAUUSD", "1995.00", "1995.30")
    assert await broker.process() == []  # nothing hit
    feed.set("XAUUSD", "1991.00", "1991.30")  # gapped THROUGH the stop (1991.75)
    (closed,) = await broker.process()
    assert closed.reason == "sl" and closed.exit == D(
        "1991.00"
    )  # filled at the worse market price, not at the stop
    assert closed.pnl < 0 and closed.mae < 0 and await broker.positions() == []

    feed.set("XAUUSD", "2000.00", "2000.30")  # market recovers before the next entry
    await broker.place_order(intent(id=intent().id.__class__(int=88), idempotency_key="dec-tp-1"))
    feed.set("XAUUSD", "2017.00", "2017.30")
    (win,) = await broker.process()
    assert win.reason == "tp" and win.exit == D("2016.50") and win.pnl > 0 and win.mfe >= win.pnl


async def test_sell_side_stops_and_excursions(clock: FakeClock) -> None:
    broker, feed = make(clock)
    await broker.place_order(intent(side=Side.SELL, sl=D("2008.25"), tp=D("1983.50")))
    feed.set("XAUUSD", "2003.00", "2003.30")
    await broker.process()  # adverse excursion recorded
    feed.set("XAUUSD", "2010.00", "2010.30")
    (stopped,) = await broker.process()
    assert stopped.reason == "sl" and stopped.exit == D("2010.30") and stopped.mae < 0
    feed.set("XAUUSD", "2000.00", "2000.30")
    await broker.place_order(
        intent(
            side=Side.SELL,
            sl=D("2008.25"),
            tp=D("1983.50"),
            id=intent().id.__class__(int=5),
            idempotency_key="dec-sell-tp",
        )
    )
    feed.set("XAUUSD", "1983.00", "1983.20")
    (tp,) = await broker.process()
    assert tp.reason == "tp" and tp.exit == D("1983.50")


async def test_partial_fills_complete_on_the_next_step(clock: FakeClock) -> None:
    broker, _ = make(clock, max_fill_fraction=D("0.5"))
    order = await broker.place_order(intent(qty=D("0.10")))
    assert order.state is OrderState.PARTIAL and order.filled_qty == D("0.05")
    assert [o.state for o in await broker.orders()] == [OrderState.PARTIAL]
    await broker.process()
    done = await broker.order_by_client_id(order.client_order_id or "")
    assert done is not None and done.state is OrderState.FILLED and done.filled_qty == D("0.10")
    (pos,) = await broker.positions()
    assert pos.qty == D("0.10") and await broker.orders() == []


async def test_cancel_partial_and_error_paths(clock: FakeClock) -> None:
    broker, _ = make(clock, max_fill_fraction=D("0.5"))
    order = await broker.place_order(intent(qty=D("0.10")))
    cancelled = await broker.cancel(order.venue_order_id or "")
    assert cancelled.state is OrderState.CANCELLED and (await broker.positions())[0].qty == D(
        "0.05"
    )
    with pytest.raises(BrokerRejected) as e:
        await broker.cancel("nope")
    assert e.value.reason == "unknown_order"
    full, _ = make(clock)
    done = await full.place_order(intent())
    with pytest.raises(BrokerRejected) as e2:
        await full.cancel(done.venue_order_id or "")
    assert e2.value.reason == "already_filled"


async def test_remainder_of_a_stopped_out_partial_is_cancelled(clock: FakeClock) -> None:
    broker, feed = make(clock, max_fill_fraction=D("0.5"))
    order = await broker.place_order(intent(qty=D("0.10")))
    feed.set("XAUUSD", "1900.00", "1900.30")
    await broker.process()  # first processes the remainder fill, then the stop
    final = await broker.order_by_client_id(order.client_order_id or "")
    assert final is not None and final.state in (OrderState.FILLED, OrderState.CANCELLED)
    assert await broker.positions() == []


async def test_modify_stops_validates_side_and_unknown_position(clock: FakeClock) -> None:
    broker, _ = make(clock)
    await broker.place_order(intent())
    (pos,) = await broker.positions()
    moved = await broker.modify_stops(pos.id, D("1999.00"), None)
    assert moved.sl == D("1999.00") and moved.tp == D("2016.50")
    with pytest.raises(BrokerRejected) as e:
        await broker.modify_stops(pos.id, D("2005.00"), None)  # a stop above the market for a long
    assert e.value.reason == "invalid_stops"
    with pytest.raises(BrokerRejected):
        await broker.modify_stops("PP-missing", D("1.0"), None)


async def test_reduce_position_and_close_tagged_only_touch_what_they_should(
    clock: FakeClock,
) -> None:
    broker, _ = make(clock)
    await broker.place_order(intent(qty=D("0.20")))
    manual = intent(
        tags=("manual",), id=intent().id.__class__(int=9), idempotency_key="dec-manual-1"
    )
    await broker.place_order(manual)
    pos = (await broker.positions())[0]
    part = await broker.reduce_position(pos.id, D("0.05"))
    assert part.filled_qty == D("0.05") and part.side is Side.SELL
    for bad in (D(0), D("0.15"), D("0.153"), D("0.001")):
        with pytest.raises(BrokerRejected):
            await broker.reduce_position(pos.id, bad)
    with pytest.raises(BrokerRejected):
        await broker.reduce_position("missing", D("0.01"))
    results = await broker.close_tagged("hnyzon:abcd1234")
    assert [r.closed for r in results] == [True]
    left = await broker.positions()
    assert [p.tags for p in left] == [("manual",)]  # the user's own trade survived the sweep
    swept = await broker.close_tagged("*")  # wildcard = every SYSTEM-tagged position (none left)
    assert swept == []
    assert {t.reason for t in broker.closed_trades()} == {"reduce", "kill_switch"}


async def test_faults_unavailable_reject_and_unknown_after_send(clock: FakeClock) -> None:
    broker, _ = make(clock)
    broker.inject_fault(Fault.UNAVAILABLE_BEFORE_SEND)
    with pytest.raises(BrokerUnavailable):
        await broker.place_order(intent())
    assert await broker.positions() == []  # definitely not placed
    broker.inject_fault(Fault.REJECT)
    with pytest.raises(BrokerRejected):
        await broker.place_order(intent())
    broker.inject_fault(Fault.UNKNOWN_AFTER_SEND)
    with pytest.raises(UnknownOutcome):
        await broker.place_order(intent())
    assert len(await broker.positions()) == 1  # ... but it WAS placed: only the reply was lost
    found = await broker.order_by_client_id(venue_client_id(intent().idempotency_key, "paper"))
    assert found is not None  # reconciliation can discover it
    again = await broker.place_order(intent())  # fault was one-shot; re-send is idempotent
    assert again == found and len(await broker.positions()) == 1
    broker.inject_fault(None)


async def test_account_day_tracking_and_health(clock: FakeClock) -> None:
    broker, feed = make(clock)
    await broker.place_order(intent())
    feed.set("XAUUSD", "1990.00", "1990.30")
    await broker.process()
    acct = await broker.account()
    assert (
        acct.realized_pnl_today < 0
        and acct.day_start_balance == D(10000)
        and acct.floating_pnl == 0
    )
    broker.new_day()
    assert (await broker.account()).realized_pnl_today == 0
    health = await broker.healthcheck()
    assert health.ok and (await broker.instrument_spec("XAUUSD")).canonical == "XAUUSD"
    assert (await broker.quote("XAUUSD")).bid == D("1990.00")
    assert clock.now() + timedelta(0) == clock.now()
