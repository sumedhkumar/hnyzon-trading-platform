"""FR-M7-02: ONE behavioural contract for every broker adapter (paper + each real adapter against its fake venue)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from decimal import Decimal
from pathlib import Path

import pytest

from app.brokers.errors import BrokerError, BrokerRejected, BrokerUnavailable, UnknownOutcome
from app.brokers.history import HistorySource
from app.brokers.paper import Fault, PaperBroker, PaperConfig
from app.core.clock import FakeClock
from app.core.enums import Environment, OrderState, Side, Venue
from app.core.tags import is_system_tag, tag_matches_strategy, venue_client_id
from tests.builders import order_intent
from tests.fakes import ManualFeed
from tests.venues.bybit_venue import KEY, SECRET, FakeBybit
from tests.venues.harness import STRATEGY, Harness

D = Decimal


async def no_sleep(_: float) -> None:
    return None


async def paper_harness(clock: FakeClock) -> Harness:
    feed = ManualFeed(clock)
    feed.set("XAUUSD", "2000.00", "2000.30")
    broker = PaperBroker(clock, feed, config=PaperConfig())

    async def manual() -> None:
        await broker.place_order(
            order_intent(
                tags=("manual",), idempotency_key="dec-manual-by-hand", sl=D("1990"), tp=D("2030")
            )
        )

    def refuse(on: bool) -> None:
        broker.inject_fault(Fault.UNAVAILABLE_BEFORE_SEND if on else None)

    async def process() -> None:
        await broker.process()

    return Harness(
        "paper", broker, Venue.PAPER, Environment.PAPER, "XAUUSD", D("0.10"), D("0.04"), D("0.001"),
        D("8"), D("16"), lambda b, a: feed.set("XAUUSD", b, a), manual, refuse,
        lambda: broker.inject_fault(Fault.UNKNOWN_AFTER_SEND), lambda: len(broker._orders), process,
    )  # fmt: skip


async def bybit_harness(clock: FakeClock) -> Harness:
    from app.brokers.base import StaticCredentials
    from app.brokers.bybit import TESTNET, BybitBroker

    venue = FakeBybit(clock)
    broker = BybitBroker(
        clock, StaticCredentials(api_key=KEY, api_secret=SECRET), environment=Environment.DEMO, base_url=TESTNET,
        transport=venue.transport(), sleep=no_sleep,
    )  # fmt: skip

    async def manual() -> None:
        venue.add_manual_position("ETHUSDT", "Buy", "1", "3000")

    def refuse(on: bool) -> None:
        venue.down = on

    def lose() -> None:
        venue.drop_next_write = True

    async def process() -> None:
        return None

    return Harness(
        "bybit", broker, Venue.BYBIT, Environment.DEMO, "BTCUSDT", D("0.010"), D("0.004"), D("0.0005"),
        D("600"), D("1200"), lambda b, a: venue.market_move("BTCUSDT", b, a), manual, refuse, lose,
        lambda: len(venue.requests), process, [KEY, SECRET],
    )  # fmt: skip


async def dhan_harness(clock: FakeClock) -> Harness:
    from app.brokers.base import StaticCredentials
    from app.brokers.dhan import SANDBOX_URL, DhanBroker
    from app.data.providers.dhan import DhanProvider, DhanScripMaster
    from tests.fakes import FakeKeyVault
    from tests.venues.dhan_venue import CLIENT_ID, TOKEN, FakeDhan

    venue = FakeDhan(clock)
    scrip = DhanScripMaster.from_csv(
        (Path(__file__).parent / "fixtures/dhan/scrip_master_compact.csv").read_text(
            encoding="utf-8"
        )
    )
    provider = DhanProvider(clock, FakeKeyVault(), scrip_master=scrip)
    broker = DhanBroker(
        clock, StaticCredentials(access_token=TOKEN, client_id=CLIENT_ID), provider, environment=Environment.DEMO,
        base_url=SANDBOX_URL, transport=venue.transport(), sleep=no_sleep,
    )  # fmt: skip

    async def manual() -> None:
        venue.add_manual_position("1333", 5, "1500")

    def refuse(on: bool) -> None:
        venue.down = on

    def lose() -> None:
        venue.drop_next_write = True

    async def process() -> None:
        return None

    return Harness(
        "dhan", broker, Venue.DHAN, Environment.DEMO, "NSE:RELIANCE", D("10"), D("4"), D("0.5"),
        D("30"), D("60"), lambda b, a: venue.market_move("2885", b, a), manual, refuse, lose,
        lambda: len(venue.requests), process, [TOKEN, CLIENT_ID],
    )  # fmt: skip


async def mt5_harness(clock: FakeClock) -> Harness:
    from app.brokers.mt5 import Mt5Broker
    from tests.venues.mt5_venue import FakeMt5

    venue = FakeMt5(clock)
    broker = Mt5Broker(clock, environment=Environment.DEMO, mt5_module=venue)

    async def manual() -> None:
        venue.add_manual_position()

    def refuse(on: bool) -> None:
        venue.connected = not on

    def lose() -> None:
        venue.lose_next_answer = True

    async def process() -> None:
        return None

    return Harness(
        "mt5", broker, Venue.MT5, Environment.DEMO, "XAUUSD", D("0.10"), D("0.04"), D("0.001"),
        D("8"), D("16"), venue.market_move, manual, refuse, lose,
        lambda: len(venue.calls), process,
    )  # fmt: skip


FACTORIES = {
    "paper": paper_harness,
    "bybit": bybit_harness,
    "dhan": dhan_harness,
    "mt5": mt5_harness,
}


@pytest.fixture(params=sorted(FACTORIES))
async def h(request: pytest.FixtureRequest, clock: FakeClock) -> AsyncIterator[Harness]:
    harness = await FACTORIES[request.param](clock)
    yield harness
    close = getattr(harness.broker, "aclose", None)
    if close is not None:
        await close()


def mine(positions: list) -> list:
    return [p for p in positions if any(tag_matches_strategy(t, STRATEGY) for t in p.tags)]


# ---- placing --------------------------------------------------------------------------------------
async def test_a_market_order_fills_with_stops_attached_and_the_position_is_tagged(
    h: Harness,
) -> None:
    intent = await h.intent()
    order = await h.broker.place_order(intent)
    assert order.state in (OrderState.FILLED, OrderState.PARTIAL) and order.filled_qty > 0
    assert order.avg_fill_price is not None and order.position_id
    assert order.client_order_id == venue_client_id(
        intent.idempotency_key, h.venue.value, intent.strategy_id
    )
    (pos,) = await h.broker.positions()
    assert pos.id == order.position_id and pos.side is Side.BUY and pos.qty == order.filled_qty
    assert pos.system_tagged and mine([pos]) == [pos]
    assert pos.sl is not None and abs(pos.sl - intent.sl) < intent.sl / 200
    assert pos.tp is not None and abs(pos.tp - intent.tp) < intent.tp / 200  # type: ignore[operator]


async def test_short_orders_work_too(h: Harness) -> None:
    order = await h.broker.place_order(await h.intent(Side.SELL))
    (pos,) = await h.broker.positions()
    assert pos.side is Side.SELL and pos.id == order.position_id
    assert pos.sl is not None and pos.sl > pos.entry_price


async def test_sending_the_same_intent_twice_never_creates_a_second_position(h: Harness) -> None:
    intent = await h.intent()
    first = await h.broker.place_order(intent)
    second = await h.broker.place_order(intent)
    assert len(await h.broker.positions()) == 1
    assert second.client_order_id == first.client_order_id


async def test_lookup_by_client_id_finds_our_order_and_only_ours(h: Harness) -> None:
    intent = await h.intent()
    await h.broker.place_order(intent)
    cid = venue_client_id(intent.idempotency_key, h.venue.value, intent.strategy_id)
    found = await h.broker.order_by_client_id(cid)
    assert found is not None and found.client_order_id == cid and found.state is OrderState.FILLED
    other = venue_client_id("dec-never-sent-0001", h.venue.value, intent.strategy_id)
    assert await h.broker.order_by_client_id(other) is None


# ---- refusals -------------------------------------------------------------------------------------
async def test_a_quantity_the_venue_would_refuse_is_rejected_cleanly(h: Harness) -> None:
    with pytest.raises(BrokerRejected) as exc:
        await h.broker.place_order(await h.intent(qty=h.bad_qty))
    assert exc.value.reason == "invalid_quantity" and await h.broker.positions() == []


async def test_stops_on_the_wrong_side_of_the_market_are_rejected(h: Harness) -> None:
    tick = await h.broker.quote(h.instrument)
    with pytest.raises(BrokerRejected) as exc:
        await h.broker.place_order(await h.intent(sl=tick.ask + h.sl_distance))
    assert exc.value.reason == "invalid_stops" and await h.broker.positions() == []


async def test_an_order_for_another_environment_is_refused_without_contacting_the_venue(
    h: Harness,
) -> None:
    other = Environment.LIVE if h.environment is not Environment.LIVE else Environment.DEMO
    intent = await h.intent(environment=other)
    before = h.contacts()
    with pytest.raises(BrokerRejected) as exc:
        await h.broker.place_order(intent)
    assert exc.value.reason == "environment_mismatch" and h.contacts() == before


# ---- failure semantics (the safety core) ----------------------------------------------------------
async def test_a_connection_refused_before_sending_is_provably_safe(h: Harness) -> None:
    intent = await h.intent()
    h.refuse(True)
    with pytest.raises(BrokerUnavailable):
        await h.broker.place_order(intent)
    h.refuse(False)
    assert await h.broker.positions() == []
    cid = venue_client_id(intent.idempotency_key, h.venue.value, intent.strategy_id)
    assert await h.broker.order_by_client_id(cid) is None


async def test_a_lost_answer_is_an_unknown_outcome_that_lookup_resolves_without_a_duplicate(
    h: Harness,
) -> None:
    intent = await h.intent()
    h.lose_next_response()
    with pytest.raises(UnknownOutcome):
        await h.broker.place_order(intent)
    cid = venue_client_id(intent.idempotency_key, h.venue.value, intent.strategy_id)
    found = await h.broker.order_by_client_id(cid)
    assert found is not None and found.filled_qty > 0  # the order exists: adopt it, do NOT re-send
    assert len(await h.broker.positions()) == 1


# ---- managing positions ---------------------------------------------------------------------------
async def test_stops_can_be_tightened_and_the_venue_reflects_it(h: Harness) -> None:
    order = await h.broker.place_order(await h.intent())
    (pos,) = await h.broker.positions()
    new_sl = pos.sl + h.sl_distance / 2  # type: ignore[operator]
    moved = await h.broker.modify_stops(order.position_id, new_sl, None)  # type: ignore[arg-type]
    assert moved.sl is not None and abs(moved.sl - new_sl) < new_sl / 1000
    assert (await h.broker.positions())[0].tp == pos.tp  # the untouched leg stays


async def test_modifying_stops_of_a_missing_position_is_a_clean_rejection(h: Harness) -> None:
    with pytest.raises(BrokerRejected) as exc:
        await h.broker.modify_stops("NO-SUCH-POSITION", D("1"), None)
    assert exc.value.reason == "unknown_position"


async def test_reduce_then_close(h: Harness) -> None:
    order = await h.broker.place_order(await h.intent())
    pid = order.position_id
    assert pid is not None
    reduced = await h.broker.reduce_position(pid, h.reduce_qty)
    assert reduced.filled_qty == h.reduce_qty and reduced.side is Side.SELL
    (pos,) = await h.broker.positions()
    assert pos.qty == order.filled_qty - h.reduce_qty
    await h.broker.close_position(pid)
    assert await h.broker.positions() == []


async def test_reducing_by_the_whole_size_or_more_is_refused(h: Harness) -> None:
    order = await h.broker.place_order(await h.intent())
    with pytest.raises(BrokerRejected):
        await h.broker.reduce_position(order.position_id, order.filled_qty)  # type: ignore[arg-type]


async def test_closing_a_missing_position_is_a_clean_rejection(h: Harness) -> None:
    with pytest.raises(BrokerRejected) as exc:
        await h.broker.close_position("NO-SUCH-POSITION")
    assert exc.value.reason == "unknown_position"


async def test_the_kill_switch_closes_only_system_tagged_positions(h: Harness) -> None:
    await h.broker.place_order(await h.intent())
    await h.manual_position()
    assert len(await h.broker.positions()) == 2
    results = await h.broker.close_tagged("*")
    assert [r.closed for r in results] == [True]
    left = await h.broker.positions()
    assert len(left) == 1 and not any(
        is_system_tag(t) for t in left[0].tags
    )  # the user's trade is untouched


async def test_close_tagged_with_a_specific_tag_ignores_other_tags(h: Harness) -> None:
    await h.broker.place_order(await h.intent())
    assert await h.broker.close_tagged("hnyzon:ffffffff") == []
    assert len(await h.broker.positions()) == 1


async def test_a_stop_hit_at_the_venue_leaves_no_position_and_history_explains_it(
    h: Harness,
) -> None:
    order = await h.broker.place_order(await h.intent())
    (pos,) = await h.broker.positions()
    h.move(str(pos.sl - D("1")), str(pos.sl - D("0.5")))  # type: ignore[operator]
    await h.process()
    assert await h.broker.positions() == []
    assert isinstance(h.broker, HistorySource)
    info = await h.broker.close_info(order.position_id, pos.opened_at)  # type: ignore[arg-type]
    assert info is not None and info.pnl < 0 and info.fees >= 0


# ---- reads ----------------------------------------------------------------------------------------
async def test_account_reports_identity_environment_and_margin(h: Harness) -> None:
    acct = await h.broker.account()
    assert acct.venue is h.venue and acct.environment is h.environment
    assert acct.equity > 0 and acct.free_margin is not None and acct.free_margin > 0
    assert "****" in acct.account_ref and acct.account_ref == (await h.broker.account()).account_ref


async def test_quote_is_a_sane_book_with_a_timestamp(h: Harness, clock: FakeClock) -> None:
    tick = await h.broker.quote(h.instrument)
    assert 0 < tick.bid < tick.ask and abs((clock.now() - tick.time).total_seconds()) < 5


async def test_instrument_spec_matches_the_instrument_master(h: Harness) -> None:
    spec = await h.broker.instrument_spec(h.instrument)
    assert spec.canonical == h.instrument and spec.tick_size > 0 and spec.lot_step > 0


async def test_orders_lists_only_working_orders(h: Harness) -> None:
    await h.broker.place_order(await h.intent())
    assert await h.broker.orders() == []  # market orders fill at once


async def test_healthcheck_reports_ok_and_failure_without_raising(h: Harness) -> None:
    assert (await h.broker.healthcheck()).ok
    h.refuse(True)
    health = await h.broker.healthcheck()
    h.refuse(False)
    if h.name != "paper":  # the paper broker has no network to lose
        assert not health.ok


async def test_secrets_never_appear_in_reprs_errors_or_logs(
    h: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    texts = [repr(h.broker), str(h.broker)]
    try:
        await h.broker.place_order(await h.intent(qty=h.bad_qty))
    except BrokerError as exc:
        texts.append(str(exc))
    h.lose_next_response()
    try:
        await h.broker.place_order(await h.intent())
    except BrokerError as exc:
        texts.append(str(exc))
    texts.append(caplog.text)
    for secret in h.secrets:
        assert all(secret not in t for t in texts)


async def test_unknown_instruments_fail_closed(h: Harness) -> None:
    with pytest.raises(Exception, match=r"(?i)instrument|mapped|unknown"):
        await h.broker.instrument_spec("NOT-A-SYMBOL")


def test_every_adapter_module_is_covered_by_the_conformance_run() -> None:
    adapters = {p.stem for p in Path("backend/app/brokers").glob("*.py")} - {
        "__init__", "base", "errors", "history", "registry", "paper", "linking", "factory",
    }  # fmt: skip
    assert adapters <= set(FACTORIES), (
        f"adapters without conformance coverage: {adapters - set(FACTORIES)}"
    )
