"""MT5 adapter specifics beyond the shared conformance suite: retcodes, account type, tagging, history."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from app.brokers.base import StaticCredentials
from app.brokers.errors import (
    BrokerAuthError,
    BrokerRateLimited,
    BrokerRejected,
    BrokerUnavailable,
    EnvironmentMismatchError,
    UnknownOutcome,
)
from app.brokers.mt5 import Mt5Broker
from app.core.clock import FakeClock
from app.core.enums import Environment, Venue
from app.core.tags import is_mt5_system_magic, mt5_magic, mt5_position_tag
from tests.builders import order_intent
from tests.venues.harness import STRATEGY, TENANT
from tests.venues.mt5_venue import FakeMt5

D = Decimal


def intent(**kw: object):  # type: ignore[no-untyped-def]
    base: dict[str, object] = dict(
        tenant_id=TENANT, strategy_id=STRATEGY, instrument="XAUUSD", venue=Venue.MT5, environment=Environment.DEMO,
        qty=D("0.10"), sl=D("1992"), tp=D("2016"), idempotency_key="dec-mt5-specific-0001",
    )  # fmt: skip
    return order_intent(**{**base, **kw})


@pytest.fixture
def venue(clock: FakeClock) -> FakeMt5:
    return FakeMt5(clock)


@pytest.fixture
def broker(clock: FakeClock, venue: FakeMt5) -> Mt5Broker:
    return Mt5Broker(clock, environment=Environment.DEMO, mt5_module=venue)


def test_without_the_sdk_the_adapter_refuses_to_exist(
    clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.brokers.mt5.import_mt5", lambda: None)
    with pytest.raises(BrokerUnavailable, match="MetaTrader5"):
        Mt5Broker(clock, environment=Environment.DEMO)


# ---- account type -----------------------------------------------------------------------------------
async def test_the_terminal_account_type_must_match_the_declared_environment(
    clock: FakeClock,
) -> None:
    real = FakeMt5(clock, demo=False)
    with pytest.raises(EnvironmentMismatchError):
        await Mt5Broker(clock, environment=Environment.DEMO, mt5_module=real).verify_credentials()
    assert (
        await Mt5Broker(clock, environment=Environment.LIVE, mt5_module=real).verify_credentials()
        == "mt5-****2345"
    )
    assert (
        await Mt5Broker(clock, environment=Environment.LIVE, mt5_module=real).account()
    ).environment is Environment.LIVE


async def test_a_terminal_without_a_login_is_an_auth_error(
    clock: FakeClock, venue: FakeMt5
) -> None:
    venue.connected = False
    with pytest.raises(BrokerAuthError):
        await Mt5Broker(clock, environment=Environment.DEMO, mt5_module=venue).verify_credentials()
    with pytest.raises(BrokerUnavailable):
        await Mt5Broker(clock, environment=Environment.DEMO, mt5_module=venue).account()
    assert not (
        await Mt5Broker(clock, environment=Environment.DEMO, mt5_module=venue).healthcheck()
    ).ok


# ---- symbols ----------------------------------------------------------------------------------------
async def test_broker_symbol_suffixes_are_discovered_and_reported_back_canonically(
    broker: Mt5Broker, venue: FakeMt5
) -> None:
    spec = await broker.instrument_spec("XAUUSD")
    assert (
        spec.venue_symbol == "XAUUSDm"
        and spec.lot_step == D("0.01")
        and spec.contract_multiplier == D(100)
    )
    await broker.place_order(intent())
    (pos,) = await broker.positions()
    assert pos.instrument == "XAUUSD"


async def test_a_symbol_the_terminal_does_not_have_is_refused(
    broker: Mt5Broker, venue: FakeMt5, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(venue, "symbol_info", lambda name: None)
    with pytest.raises(BrokerRejected) as e:
        await broker.place_order(intent())
    assert e.value.reason == "trading_disabled"


# ---- retcodes ---------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("retcode", "reason"),
    [
        (10014, "invalid_quantity"),
        (10016, "invalid_stops"),
        (10018, "market_closed"),
        (10019, "insufficient_margin"),
        (10027, "trading_disabled"),
        (10004, "price_moved"),
        (99999, "venue_99999"),
    ],
)
async def test_definitive_refusals_map_to_stable_reasons(
    broker: Mt5Broker, venue: FakeMt5, retcode: int, reason: str
) -> None:
    venue.force_retcode = retcode
    with pytest.raises(BrokerRejected) as e:
        await broker.place_order(intent())
    assert e.value.reason == reason and await broker.positions() == []


@pytest.mark.parametrize("retcode", [10012, 10021, 10031, 10032])
async def test_ambiguous_retcodes_are_unknown_outcomes_never_blind_retries(
    broker: Mt5Broker, venue: FakeMt5, retcode: int
) -> None:
    venue.force_retcode = retcode
    with pytest.raises(UnknownOutcome):
        await broker.place_order(intent())


async def test_too_many_requests_is_rate_limiting_and_autotrading_off_is_a_refusal(
    broker: Mt5Broker, venue: FakeMt5
) -> None:
    venue.force_retcode = 10024
    with pytest.raises(BrokerRateLimited):
        await broker.place_order(intent())
    venue.force_retcode = 10026
    with pytest.raises(BrokerRejected) as e:
        await broker.place_order(intent(idempotency_key="dec-mt5-specific-0002"))
    assert e.value.reason == "trading_disabled"


async def test_the_best_supported_filling_mode_is_used(clock: FakeClock, venue: FakeMt5) -> None:
    seen: list[int] = []
    real = venue.order_send

    def spy(request):  # type: ignore[no-untyped-def]
        seen.append(request["type_filling"])
        return real(request)

    venue.order_send = spy  # type: ignore[method-assign]
    broker = Mt5Broker(clock, environment=Environment.DEMO, mt5_module=venue)
    for i, (mode, expected) in enumerate(((2, 1), (1, 0), (0, 2))):  # IOC, FOK, RETURN
        venue.filling_mode = mode
        await broker.place_order(intent(idempotency_key=f"dec-mt5-fill-{i:04d}"))
        assert seen[-1] == expected


# ---- tagging ----------------------------------------------------------------------------------------
async def test_positions_are_tagged_by_the_strategy_magic_and_manual_ones_are_not(
    broker: Mt5Broker, venue: FakeMt5
) -> None:
    await broker.place_order(intent())
    venue.add_manual_position("0.05")
    positions = {p.qty: p for p in await broker.positions()}
    assert positions[D("0.10")].tags == (mt5_position_tag(mt5_magic(STRATEGY)),)
    assert is_mt5_system_magic(mt5_magic(STRATEGY)) and positions[D("0.1")] is not None
    manual = [p for p in await broker.positions() if not p.tags]
    assert len(manual) == 1


# ---- pending orders / modify ------------------------------------------------------------------------
async def test_working_orders_can_be_found_listed_and_cancelled(
    broker: Mt5Broker, venue: FakeMt5
) -> None:
    ticket = venue.add_pending("hz-pending-lookup")
    (o,) = await broker.orders()
    assert o.venue_order_id == str(ticket) and o.state.value == "acked"
    found = await broker.order_by_client_id("hz-pending-lookup")
    assert found is not None and found.filled_qty == 0
    cancelled = await broker.cancel(str(ticket))
    assert cancelled.state.value == "cancelled" and await broker.orders() == []
    with pytest.raises(BrokerRejected) as e:
        await broker.cancel(str(ticket))
    assert e.value.reason == "unknown_order"


async def test_unchanged_stops_are_not_an_error_and_wrong_ones_are_refused(
    broker: Mt5Broker, venue: FakeMt5
) -> None:
    order = await broker.place_order(intent())
    (pos,) = await broker.positions()
    same = await broker.modify_stops(order.position_id, pos.sl, pos.tp)  # type: ignore[arg-type]
    assert same.sl == pos.sl
    with pytest.raises(BrokerRejected) as e:
        await broker.modify_stops(order.position_id, D("2500"), None)  # type: ignore[arg-type]
    assert e.value.reason == "invalid_stops"
    with pytest.raises(BrokerRejected):
        await broker.modify_stops("not-a-ticket", D("1"), None)
    with pytest.raises(BrokerRejected):
        await broker.reduce_position(order.position_id, D("0.005"))  # type: ignore[arg-type]


# ---- history ----------------------------------------------------------------------------------------
async def test_close_history_explains_the_exit_reason_and_costs(
    broker: Mt5Broker, venue: FakeMt5, clock: FakeClock
) -> None:
    order = await broker.place_order(intent())
    assert await broker.close_info(order.position_id) is None  # type: ignore[arg-type]  # still open
    venue.market_move("1991.00", "1991.30")
    info = await broker.close_info(order.position_id)  # type: ignore[arg-type]
    assert info is not None and info.reason == "sl" and info.pnl < 0 and info.fees == D("0.35")
    assert await broker.close_info("nope") is None
    second = await broker.place_order(
        intent(idempotency_key="dec-mt5-specific-0002", sl=D("1980"), tp=D("1995"))
    )
    venue.market_move(
        "1996.00", "1996.30"
    )  # long: below the target? target 1995 <= price => invalid; use fresh quotes
    venue.set_quote("2010.00", "2010.30")
    third = await broker.place_order(
        intent(idempotency_key="dec-mt5-specific-0003", sl=D("2002"), tp=D("2020"))
    )
    venue.market_move("2021.00", "2021.30")
    tp_info = await broker.close_info(third.position_id, clock.now() - timedelta(minutes=5))  # type: ignore[arg-type]
    assert tp_info is not None and tp_info.reason == "tp" and tp_info.pnl > 0
    _ = second


async def test_server_time_offset_is_removed_from_quotes_and_positions(
    clock: FakeClock, venue: FakeMt5
) -> None:
    broker = Mt5Broker(
        clock, environment=Environment.DEMO, mt5_module=venue, server_offset=timedelta(hours=2)
    )
    tick = await broker.quote("XAUUSD")
    assert tick.time == clock.now() - timedelta(
        hours=2
    )  # the fake stamps UTC; the adapter subtracts the offset


async def test_realized_pnl_today_comes_from_closing_deals(
    broker: Mt5Broker, venue: FakeMt5
) -> None:
    await broker.place_order(intent())
    venue.market_move("1991.00", "1991.30")
    acct = await broker.account()
    assert (
        acct.realized_pnl_today < 0
        and acct.day_start_balance == acct.balance - acct.realized_pnl_today
    )


# ---- logging the local terminal in with stored credentials ----------------------------------------------
SECRET = "Sup3r-Secret-pw"


def with_creds(clock: FakeClock, fake: FakeMt5, **kw: str) -> Mt5Broker:
    values = {"login": "5012345", "password": SECRET, "server": "Demo-Server", **kw}
    return Mt5Broker(
        clock,
        environment=Environment.DEMO,
        mt5_module=fake,
        credentials=StaticCredentials(**values),
    )


async def test_the_adapter_logs_the_terminal_in_with_the_stored_credentials(
    clock: FakeClock,
) -> None:
    fake = FakeMt5(clock)
    fake.accounts = {5012345: (SECRET, "Demo-Server")}
    fake.account_login = 0
    broker = with_creds(clock, fake)
    assert await broker.verify_credentials() == "mt5-****2345"
    assert fake.login_args[0][1:] == (5012345, SECRET, "Demo-Server")
    await broker.account()
    assert len(fake.login_args) == 1  # already on the account: no second login


async def test_a_wrong_password_is_an_auth_error_that_never_echoes_the_secret(
    clock: FakeClock,
) -> None:
    fake = FakeMt5(clock)
    fake.accounts = {5012345: ("other", "Demo-Server")}
    fake.account_login = 0
    fake.connected = False
    broker = with_creds(clock, fake)
    with pytest.raises(BrokerAuthError) as err:
        await broker.verify_credentials()
    assert SECRET not in str(err.value) and SECRET not in repr(broker)


async def test_a_missing_terminal_is_unavailable_with_a_hint(clock: FakeClock) -> None:
    fake = FakeMt5(clock)
    fake.terminal_missing = True
    fake.connected = False
    with pytest.raises(BrokerUnavailable, match="HNYZON_MT5_TERMINAL_PATH"):
        await with_creds(clock, fake).verify_credentials()


async def test_a_non_numeric_login_is_refused(clock: FakeClock) -> None:
    with pytest.raises(BrokerAuthError, match="numeric"):
        await with_creds(clock, FakeMt5(clock), login="abc").verify_credentials()


async def test_the_adapter_logs_in_again_when_the_terminal_was_switched_to_another_account(
    clock: FakeClock,
) -> None:
    fake = FakeMt5(clock)
    fake.accounts = {5012345: (SECRET, "Demo-Server"), 999: ("x", "y")}
    broker = with_creds(clock, fake)
    await broker.verify_credentials()
    fake.account_login = 999
    await broker.account()
    assert fake.account_login == 5012345 and "login" in fake.calls


async def test_an_investor_password_is_refused(clock: FakeClock) -> None:
    fake = FakeMt5(clock)
    fake.account_trade_allowed = False
    with pytest.raises(BrokerAuthError, match="investor"):
        await with_creds(clock, fake).verify_credentials()


async def test_the_link_warns_when_algo_trading_is_off(clock: FakeClock) -> None:
    fake = FakeMt5(clock)
    fake.trade_allowed = False
    assert "Algo Trading" in (await with_creds(clock, fake).link_warnings())[0]
