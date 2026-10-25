"""Bybit adapter specifics beyond the shared conformance suite: auth, signing, error mapping, attribution."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest

from app.brokers.base import StaticCredentials, VaultCredentials, mask_account, plain
from app.brokers.bybit import DEMO, MAINNET, TESTNET, BybitBroker
from app.brokers.errors import (
    BrokerAuthError,
    BrokerRateLimited,
    BrokerRejected,
    BrokerUnavailable,
    EnvironmentMismatchError,
    UnknownOutcome,
)
from app.core.clock import FakeClock
from app.core.enums import Environment
from tests.builders import order_intent
from tests.fakes import FakeKeyVault
from tests.venues.bybit_venue import KEY, SECRET, FakeBybit
from tests.venues.harness import STRATEGY, TENANT

D = Decimal


async def no_sleep(_: float) -> None:
    return None


def make(clock: FakeClock, venue: FakeBybit, **kw: object) -> BybitBroker:
    return BybitBroker(
        clock,
        kw.pop("credentials", StaticCredentials(api_key=KEY, api_secret=SECRET)),  # type: ignore[arg-type]
        environment=Environment.DEMO,
        base_url=TESTNET,
        transport=venue.transport(),
        sleep=no_sleep,
        **kw,  # type: ignore[arg-type]
    )


def intent(**kw: object):  # type: ignore[no-untyped-def]
    base: dict[str, object] = dict(
        tenant_id=TENANT, strategy_id=STRATEGY, instrument="BTCUSDT", venue="bybit", environment=Environment.DEMO,
        qty=D("0.010"), sl=D("59400"), tp=D("61200"), idempotency_key="dec-bybit-specific-0001",
    )  # fmt: skip
    return order_intent(**{**base, **kw})


@pytest.fixture
def venue(clock: FakeClock) -> FakeBybit:
    return FakeBybit(clock)


# ---- environment ------------------------------------------------------------------------------------
def test_the_base_url_decides_the_environment_and_must_match_the_declared_one(
    clock: FakeClock,
) -> None:
    creds = StaticCredentials(api_key=KEY, api_secret=SECRET)
    for url, env in (
        (MAINNET, Environment.LIVE),
        (TESTNET, Environment.DEMO),
        (DEMO, Environment.DEMO),
    ):
        assert BybitBroker(clock, creds, environment=env, base_url=url).environment is env
    with pytest.raises(EnvironmentMismatchError):
        BybitBroker(
            clock, creds, environment=Environment.DEMO, base_url=MAINNET
        )  # live keys on a DEMO badge
    with pytest.raises(EnvironmentMismatchError):
        BybitBroker(clock, creds, environment=Environment.LIVE, base_url=TESTNET)
    with pytest.raises(EnvironmentMismatchError):
        BybitBroker(clock, creds, environment=Environment.DEMO, base_url="https://evil.example")


# ---- credentials ------------------------------------------------------------------------------------
async def test_a_trade_only_key_is_accepted_and_masked(clock: FakeClock, venue: FakeBybit) -> None:
    assert (
        await make(clock, venue).verify_credentials()
        == mask_account("bybit", venue.uid)
        == "bybit-****5432"
    )


@pytest.mark.parametrize(
    ("perms", "read_only", "needle"),
    [
        ({"ContractTrade": ["Order"], "Wallet": ["AccountTransfer", "Withdraw"]}, 0, "withdraw"),
        ({"ContractTrade": ["Order"]}, 1, "read-only"),
        ({"Spot": ["SpotTrade"]}, 0, "Contract Trade"),
    ],
)
async def test_unsafe_or_useless_keys_are_refused_at_link_time(
    clock: FakeClock, venue: FakeBybit, perms: dict, read_only: int, needle: str
) -> None:
    venue.permissions, venue.read_only = perms, read_only
    with pytest.raises(BrokerAuthError, match=f"(?i){needle}"):
        await make(clock, venue).verify_credentials()


async def test_missing_or_wrong_credentials_are_auth_errors_never_requests_with_blank_keys(
    clock: FakeClock, venue: FakeBybit
) -> None:
    with pytest.raises(BrokerAuthError):
        await make(clock, venue, credentials=StaticCredentials()).account()
    assert venue.requests == []
    wrong = make(
        clock, venue, credentials=StaticCredentials(api_key=KEY, api_secret="not-the-secret")
    )
    with pytest.raises(BrokerAuthError):
        await wrong.account()


async def test_vault_credentials_are_read_at_call_time_and_a_missing_secret_is_an_auth_error(
    clock: FakeClock, venue: FakeBybit
) -> None:
    vault = FakeKeyVault()
    creds = VaultCredentials(vault, {"api_key": "bybit:key", "api_secret": "bybit:secret"})
    broker = make(clock, venue, credentials=creds)
    with pytest.raises(BrokerAuthError):
        await broker.account()  # nothing stored yet
    await vault.put_secret("bybit:key", KEY)
    await vault.put_secret("bybit:secret", SECRET)
    assert (await broker.account()).equity > 0
    await vault.revoke("bybit:secret")
    with pytest.raises(BrokerAuthError):
        await broker.account()  # revocation takes effect immediately - nothing is cached
    assert SECRET not in repr(creds) and "bybit:secret" not in repr(creds)


# ---- error classification ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("code", "exc"),
    [
        (10003, BrokerAuthError),
        (10010, BrokerAuthError),
        (10006, BrokerRateLimited),
        (10016, UnknownOutcome),
        (110007, BrokerRejected),
    ],
)
async def test_venue_codes_map_to_the_right_safety_class_on_orders(
    clock: FakeClock, venue: FakeBybit, code: int, exc: type[Exception]
) -> None:
    venue.code_next = (code, "msg")
    with pytest.raises(exc):
        await make(clock, venue).place_order(intent())


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        ("ab not enough for new order", "insufficient_margin"),
        ("Qty invalid", "invalid_quantity"),
        ("StopLoss:... should lower than base_price", "invalid_stops"),
        ("Symbol invalid", "trading_disabled"),
        ("something else entirely", "venue_10001"),
    ],
)
async def test_rejection_messages_become_stable_reasons(
    clock: FakeClock, venue: FakeBybit, message: str, reason: str
) -> None:
    venue.code_next = (10001, message)
    with pytest.raises(BrokerRejected) as e:
        await make(clock, venue).place_order(intent())
    assert e.value.reason == reason


async def test_unknown_codes_without_a_known_meaning_are_rejections_with_a_safe_message(
    clock: FakeClock, venue: FakeBybit
) -> None:
    venue.code_next = (99999, "raw venue text that may contain secrets")
    with pytest.raises(BrokerRejected) as e:
        await make(clock, venue).place_order(intent())
    assert e.value.reason == "venue_99999" and "raw venue text" not in str(e.value)


async def test_http_level_failures(clock: FakeClock, venue: FakeBybit) -> None:
    broker = make(clock, venue)
    for status, exc in ((401, BrokerAuthError), (403, BrokerAuthError), (429, BrokerRateLimited)):
        venue.http_status_next = status
        with pytest.raises(exc):
            await broker.account()
    venue.http_status_next = 500
    with pytest.raises(UnknownOutcome):  # a 5xx on an ORDER may have been processed
        await broker.place_order(intent())
    assert venue.positions == {}


async def test_reads_are_retried_but_writes_never_are(clock: FakeClock, venue: FakeBybit) -> None:
    broker = make(clock, venue)
    venue.http_status_next = 500
    assert (await broker.account()).equity > 0  # one 5xx, then success
    venue.http_status_next = 500
    with pytest.raises(UnknownOutcome):
        await broker.place_order(intent())
    assert [m for m, p in venue.requests if p == "/v5/order/create"] == [
        "POST"
    ]  # exactly one attempt


async def test_unreadable_and_unexpected_answers_fail_safe(clock: FakeClock) -> None:
    def junk(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, text="<html>gateway</html>")
        return httpx.Response(200, json=["not", "a", "dict"])

    broker = BybitBroker(
        clock, StaticCredentials(api_key=KEY, api_secret=SECRET), environment=Environment.DEMO, base_url=TESTNET,
        transport=httpx.MockTransport(junk), sleep=no_sleep,
    )  # fmt: skip
    with pytest.raises(UnknownOutcome):
        await broker.place_order(intent())
    with pytest.raises(BrokerUnavailable):
        await broker.account()


# ---- market data ------------------------------------------------------------------------------------
async def test_unusable_books_are_refused(clock: FakeClock, venue: FakeBybit) -> None:
    broker = make(clock, venue)
    venue.set_quote("BTCUSDT", "0", "0")
    with pytest.raises(BrokerUnavailable):
        await broker.quote("BTCUSDT")
    venue.set_quote("BTCUSDT", "60010", "60000")  # crossed
    with pytest.raises(BrokerUnavailable):
        await broker.quote("BTCUSDT")
    del venue.quotes["BTCUSDT"]
    with pytest.raises(BrokerUnavailable):
        await broker.quote("BTCUSDT")


# ---- positions / attribution ------------------------------------------------------------------------
async def test_positions_opened_by_hand_have_no_tag_and_known_ids_get_the_fallback_tag(
    clock: FakeClock, venue: FakeBybit
) -> None:
    venue.add_manual_position("ETHUSDT", "Buy", "1", "3000")

    async def known() -> set[str]:
        return {"ETHUSDT"}

    (plain_pos,) = await make(clock, venue).positions()
    assert plain_pos.tags == ()
    (known_pos,) = await make(clock, venue, known_positions=known).positions()
    assert known_pos.tags == ("hnyzon:known",)


async def test_the_strategy_is_read_back_from_the_order_that_opened_the_position(
    clock: FakeClock, venue: FakeBybit
) -> None:
    broker = make(clock, venue)
    await broker.place_order(intent())
    (pos,) = await broker.positions()
    assert pos.tags == (f"hnyzon:{STRATEGY.hex[:8]}",)
    await broker.reduce_position(
        "BTCUSDT", D("0.004")
    )  # a CLOSING order must not re-attribute the position
    (pos,) = await broker.positions()
    assert pos.tags == (f"hnyzon:{STRATEGY.hex[:8]}",)


async def test_stop_updates_that_change_nothing_are_not_errors(
    clock: FakeClock, venue: FakeBybit
) -> None:
    broker = make(clock, venue)
    await broker.place_order(intent())
    (pos,) = await broker.positions()
    again = await broker.modify_stops("BTCUSDT", pos.sl, pos.tp)
    assert again.sl == pos.sl


# ---- working orders -----------------------------------------------------------------------------------
def working(venue: FakeBybit, status: str = "New") -> dict:
    venue.orders["O-open"] = {
        "orderId": "O-open", "orderLinkId": "hz-00000000-" + "a" * 24, "symbol": "BTCUSDT", "side": "Buy", "qty": "0.01",
        "cumExecQty": "0", "avgPrice": "0", "orderStatus": status, "createdTime": "1767603600000", "updatedTime": "1767603600000",
    }  # fmt: skip
    return venue.orders["O-open"]


async def test_working_orders_can_be_listed_and_cancelled(
    clock: FakeClock, venue: FakeBybit
) -> None:
    broker = make(clock, venue)
    working(venue)
    (o,) = await broker.orders()
    assert o.state.value == "acked" and o.filled_qty == 0 and o.position_id is None
    cancelled = await broker.cancel("O-open")
    assert cancelled.state.value == "cancelled" and await broker.orders() == []


async def test_cancel_refuses_missing_and_filled_orders(clock: FakeClock, venue: FakeBybit) -> None:
    broker = make(clock, venue)
    with pytest.raises(BrokerRejected) as missing:
        await broker.cancel("nope")
    assert missing.value.reason == "unknown_order"
    working(venue, "Filled")
    with pytest.raises(BrokerRejected) as filled:
        await broker.cancel("O-open")
    assert filled.value.reason == "already_filled"


# ---- account / history --------------------------------------------------------------------------------
async def test_realized_pnl_today_reconciles_with_the_start_of_day_balance(
    clock: FakeClock, venue: FakeBybit
) -> None:
    broker = make(clock, venue)
    start = (await broker.account()).balance
    await broker.place_order(intent())
    venue.market_move("BTCUSDT", "59300", "59300.5")  # stop hit
    acct = await broker.account()
    assert (
        acct.realized_pnl_today < 0
        and acct.day_start_balance == acct.balance - acct.realized_pnl_today
    )
    assert abs(acct.day_start_balance - start) < D("0.01")


async def test_liquidation_is_reported_as_such_in_the_close_history(
    clock: FakeClock, venue: FakeBybit
) -> None:
    broker = make(clock, venue)
    await broker.place_order(intent())
    venue.market_move("BTCUSDT", "59300", "59300.5")
    venue.closed_pnl[0]["execType"] = "BustTrade"
    info = await broker.close_info("BTCUSDT")
    assert info is not None and info.reason == "liquidation" and info.fees > 0
    assert await broker.close_info("ETHUSDT") is None


async def test_health_and_close(clock: FakeClock, venue: FakeBybit) -> None:
    broker = make(clock, venue)
    assert (await broker.healthcheck()).detail == "bybit DEMO"
    await broker.aclose()


def test_helpers() -> None:
    assert (
        plain(D("0.0100")) == "0.01"
        and plain(D("1E+2")) == "100"
        and repr(StaticCredentials(a="x")) == "StaticCredentials(keys=['a'])"
    )
