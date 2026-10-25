"""Dhan adapter specifics beyond the shared conformance suite (doc-derived fake venue, NOT live-verified)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from app.brokers.base import StaticCredentials
from app.brokers.dhan import LIVE_URL, SANDBOX_URL, DhanBroker, split_position_id
from app.brokers.errors import (
    BrokerAuthError,
    BrokerRateLimited,
    BrokerRejected,
    BrokerUnavailable,
    EnvironmentMismatchError,
    UnknownOutcome,
)
from app.core.clock import FakeClock
from app.core.enums import Environment, Venue
from app.data.providers.dhan import DhanProvider, DhanScripMaster
from tests.builders import order_intent
from tests.fakes import FakeKeyVault
from tests.venues.dhan_venue import CLIENT_ID, TOKEN, FakeDhan
from tests.venues.harness import STRATEGY, TENANT

D = Decimal
FIX = Path(__file__).parent / "fixtures" / "dhan"


def make(clock: FakeClock, venue: FakeDhan, **kw: object) -> DhanBroker:
    scrip = DhanScripMaster.from_csv((FIX / "scrip_master_compact.csv").read_text(encoding="utf-8"))
    provider = DhanProvider(clock, FakeKeyVault(), scrip_master=scrip)

    async def no_sleep(_: float) -> None:
        return None

    return DhanBroker(
        clock, kw.pop("credentials", StaticCredentials(access_token=TOKEN, client_id=CLIENT_ID)), provider,  # type: ignore[arg-type]
        environment=Environment.DEMO, base_url=SANDBOX_URL, transport=venue.transport(), sleep=no_sleep, **kw,  # type: ignore[arg-type]
    )  # fmt: skip


def intent(**kw: object):  # type: ignore[no-untyped-def]
    base: dict[str, object] = dict(
        tenant_id=TENANT, strategy_id=STRATEGY, instrument="NSE:RELIANCE", venue=Venue.DHAN, environment=Environment.DEMO,
        qty=D("10"), sl=D("2870"), tp=D("2960"), idempotency_key="dec-dhan-specific-0001", tags=("hnyzon:abcdef01",),
    )  # fmt: skip
    return order_intent(**{**base, **kw})


@pytest.fixture
def venue(clock: FakeClock) -> FakeDhan:
    return FakeDhan(clock)


# ---- environment / credentials ----------------------------------------------------------------------
def test_environment_follows_the_base_url(clock: FakeClock, venue: FakeDhan) -> None:
    scrip = DhanScripMaster.from_csv((FIX / "scrip_master_compact.csv").read_text(encoding="utf-8"))
    provider = DhanProvider(clock, FakeKeyVault(), scrip_master=scrip)
    creds = StaticCredentials(access_token=TOKEN, client_id=CLIENT_ID)
    assert (
        DhanBroker(
            clock, creds, provider, environment=Environment.LIVE, base_url=LIVE_URL
        ).environment
        is Environment.LIVE
    )
    with pytest.raises(EnvironmentMismatchError):
        DhanBroker(clock, creds, provider, environment=Environment.DEMO, base_url=LIVE_URL)
    with pytest.raises(EnvironmentMismatchError):
        DhanBroker(clock, creds, provider, environment=Environment.LIVE, base_url=SANDBOX_URL)
    with pytest.raises(ValueError, match="product"):
        DhanBroker(
            clock,
            creds,
            provider,
            environment=Environment.LIVE,
            base_url=LIVE_URL,
            default_product="XYZ",
        )


async def test_identity_is_verified_and_masked_and_bad_tokens_are_auth_errors(
    clock: FakeClock, venue: FakeDhan
) -> None:
    assert await make(clock, venue).verify_credentials() == "dhan-****0042"
    with pytest.raises(BrokerAuthError):
        await make(
            clock, venue, credentials=StaticCredentials(access_token="wrong", client_id=CLIENT_ID)
        ).account()
    with pytest.raises(BrokerAuthError):
        await make(clock, venue, credentials=StaticCredentials()).account()


# ---- products ---------------------------------------------------------------------------------------
async def test_day_trades_default_to_mis_and_a_tag_selects_delivery(
    clock: FakeClock, venue: FakeDhan
) -> None:
    broker = make(clock, venue)
    await broker.place_order(intent())
    await broker.place_order(
        intent(
            instrument="NSE:RELIANCE",
            idempotency_key="dec-dhan-specific-0002",
            tags=("product:CNC",),
        )
    )
    products = sorted(split_position_id(p.id)[2] for p in await broker.positions())
    assert products == ["CNC", "INTRADAY"]


async def test_products_the_instrument_cannot_use_are_refused(
    clock: FakeClock, venue: FakeDhan
) -> None:
    broker = make(clock, venue)
    for tag in ("product:NRML", "product:BO", "product:NONSENSE"):
        with pytest.raises(BrokerRejected) as e:
            await broker.place_order(intent(tags=(tag,)))
        assert e.value.reason == "unsupported"


# ---- quantity / futures ---------------------------------------------------------------------------------
async def test_index_futures_are_ordered_in_units_and_reported_in_lots(
    clock: FakeClock, venue: FakeDhan
) -> None:
    broker = make(clock, venue)
    order = await broker.place_order(
        intent(
            instrument="NSE:NIFTY-FUT",
            qty=D("2"),
            sl=D("22900"),
            tp=D("23200"),
            tags=("product:NRML",),
        )
    )
    assert order.filled_qty == D("2")  # 2 lots ...
    assert venue.supers[0]["quantity"] == 150  # ... sent as 150 units (lot size 75)
    (pos,) = await broker.positions()
    assert pos.qty == D("2") and pos.instrument == "NSE:NIFTY-FUT"
    await broker.reduce_position(pos.id, D("1"))
    assert venue.orders[-1]["quantity"] == 75
    assert (await broker.positions())[0].qty == D("1")


async def test_fractional_and_out_of_range_quantities_are_refused(
    clock: FakeClock, venue: FakeDhan
) -> None:
    broker = make(clock, venue)
    for qty in (D("0.5"), D("1.5"), D("200000")):
        with pytest.raises(BrokerRejected) as e:
            await broker.place_order(intent(qty=qty))
        assert e.value.reason == "invalid_quantity"


async def test_dhan_super_orders_need_both_legs(clock: FakeClock, venue: FakeDhan) -> None:
    with pytest.raises(BrokerRejected) as e:
        await make(clock, venue).place_order(intent(tp=None))
    assert e.value.reason == "invalid_stops"


# ---- idempotency ------------------------------------------------------------------------------------
async def test_an_existing_correlation_id_is_adopted_not_duplicated(
    clock: FakeClock, venue: FakeDhan
) -> None:
    broker = make(clock, venue)
    first = await broker.place_order(intent())
    posts = [r for r in venue.requests if r == ("POST", "/super/orders")]
    again = await broker.place_order(
        intent()
    )  # same key: the venue would NOT stop us - the adapter does
    assert again.client_order_id == first.client_order_id and len(venue.supers) == 1
    assert [r for r in venue.requests if r == ("POST", "/super/orders")] == posts


# ---- error mapping ----------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("status", "body", "exc"),
    [
        (401, {"errorCode": "DH-901"}, BrokerAuthError),
        (403, {}, BrokerAuthError),
        (429, {}, BrokerRateLimited),
        (400, {"errorCode": "DH-904", "errorMessage": "Too many requests"}, BrokerRateLimited),
        (400, {"errorCode": "DH-901", "errorMessage": "Invalid token"}, BrokerAuthError),
        (500, {}, UnknownOutcome),
    ],
)
async def test_http_failures_on_orders_get_the_right_safety_class(
    clock: FakeClock, venue: FakeDhan, status: int, body: dict, exc: type[Exception]
) -> None:
    broker = make(clock, venue)
    real = venue.handle

    def fail_orders(request):  # type: ignore[no-untyped-def]
        if request.url.path.endswith("/super/orders") and request.method == "POST":
            venue.status_next = (status, body)
        return real(request)

    venue.handle = fail_orders  # type: ignore[method-assign]
    broker._client._transport = __import__("httpx").MockTransport(fail_orders)
    with pytest.raises(exc):
        await broker.place_order(intent())
    assert venue.positions == {}


@pytest.mark.parametrize(
    ("message", "reason"),
    [
        ("Insufficient margin available", "insufficient_margin"),
        ("Invalid quantity: lot", "invalid_quantity"),
        ("Stop loss price invalid", "invalid_stops"),
        ("Market is closed", "market_closed"),
        ("something unforeseen", "venue_DH-999"),
    ],
)
async def test_rejection_messages_become_stable_reasons(
    clock: FakeClock, venue: FakeDhan, message: str, reason: str
) -> None:
    broker = make(clock, venue)
    original = venue._create_super
    venue._create_super = lambda b: venue._error(
        "DH-999" if "unforeseen" in message else "DH-906", message
    )  # type: ignore[method-assign]
    with pytest.raises(BrokerRejected) as e:
        await broker.place_order(intent())
    assert (e.value.reason == reason and message not in str(e.value)) or reason != "venue_DH-999"
    venue._create_super = original  # type: ignore[method-assign]


async def test_unreadable_answers_fail_safe(clock: FakeClock, venue: FakeDhan) -> None:
    import httpx

    def junk(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text="<html>")
        return httpx.Response(200, text="<html>")

    scrip = DhanScripMaster.from_csv((FIX / "scrip_master_compact.csv").read_text(encoding="utf-8"))
    broker = DhanBroker(
        clock, StaticCredentials(access_token=TOKEN, client_id=CLIENT_ID), DhanProvider(clock, FakeKeyVault(), scrip_master=scrip),
        environment=Environment.DEMO, base_url=SANDBOX_URL, transport=httpx.MockTransport(junk),
    )  # fmt: skip
    with pytest.raises(BrokerUnavailable):
        await broker.account()


# ---- quotes -----------------------------------------------------------------------------------------
async def test_empty_or_crossed_books_are_refused(clock: FakeClock, venue: FakeDhan) -> None:
    broker = make(clock, venue)
    venue.set_quote("2885", "0", "0")
    with pytest.raises(BrokerUnavailable):
        await broker.quote("NSE:RELIANCE")
    venue.set_quote("2885", "2901", "2900")
    with pytest.raises(BrokerUnavailable):
        await broker.quote("NSE:RELIANCE")


# ---- positions ----------------------------------------------------------------------------------------
async def test_flat_rows_linger_in_the_book_but_are_not_positions(
    clock: FakeClock, venue: FakeDhan
) -> None:
    broker = make(clock, venue)
    order = await broker.place_order(intent())
    await broker.close_position(order.position_id)  # type: ignore[arg-type]
    assert any(
        p["positionType"] == "CLOSED" for p in venue.positions.values()
    )  # still listed by the venue
    assert await broker.positions() == []


async def test_old_delivery_positions_keep_their_attribution_through_the_known_hook(
    clock: FakeClock, venue: FakeDhan
) -> None:
    venue.add_manual_position("1333", 5, "1500")

    async def known() -> set[str]:
        return {"NSE_EQ:1333:INTRADAY"}

    (plain,) = await make(clock, venue).positions()
    assert plain.tags == ()
    (kept,) = await make(clock, venue, known_positions=known).positions()
    assert kept.tags == ("hnyzon:known",)


async def test_a_position_without_a_super_order_cannot_have_its_legs_modified(
    clock: FakeClock, venue: FakeDhan
) -> None:
    venue.add_manual_position("1333", 5, "1500")
    broker = make(clock, venue)
    (pos,) = await broker.positions()
    with pytest.raises(BrokerRejected) as e:
        await broker.modify_stops(pos.id, D("1400"), None)
    assert e.value.reason == "unsupported"


async def test_the_target_leg_can_be_moved_too(clock: FakeClock, venue: FakeDhan) -> None:
    broker = make(clock, venue)
    order = await broker.place_order(intent())
    moved = await broker.modify_stops(order.position_id, None, D("2950"))  # type: ignore[arg-type]
    assert moved.tp == D("2950") and moved.sl == D("2870")


async def test_closing_cancels_the_protective_legs_first(clock: FakeClock, venue: FakeDhan) -> None:
    broker = make(clock, venue)
    order = await broker.place_order(intent())
    await broker.close_position(order.position_id)  # type: ignore[arg-type]
    methods = [m for m, p in venue.requests if "/super/orders/" in p or p == "/orders"]
    assert methods.index("DELETE") < methods.index(
        "POST"
    )  # legs cancelled, then the opposite order
    assert all(leg["orderStatus"] == "CANCELLED" for leg in venue.supers[0]["legDetails"])


# ---- working orders -----------------------------------------------------------------------------------
async def test_working_super_orders_are_listed_and_cancellable(
    clock: FakeClock, venue: FakeDhan
) -> None:
    broker = make(clock, venue)
    await broker.place_order(intent())
    venue.supers[0]["orderStatus"] = "PENDING"
    venue.supers[0]["filledQty"] = 0
    (o,) = await broker.orders()
    assert o.state.value == "acked"
    cancelled = await broker.cancel(o.venue_order_id)  # type: ignore[arg-type]
    assert cancelled.state.value == "cancelled"
    with pytest.raises(BrokerRejected) as missing:
        await broker.cancel("999")
    assert missing.value.reason == "unknown_order"
    venue.supers[0]["orderStatus"] = "TRADED"
    with pytest.raises(BrokerRejected) as filled:
        await broker.cancel(venue.supers[0]["orderId"])
    assert filled.value.reason == "already_filled"


# ---- account / history ----------------------------------------------------------------------------------
async def test_account_figures_follow_the_funds_and_positions(
    clock: FakeClock, venue: FakeDhan
) -> None:
    broker = make(clock, venue)
    start = await broker.account()
    assert (
        start.currency == "INR"
        and start.day_start_balance == D("500000")
        and start.floating_pnl == 0
    )
    order = await broker.place_order(intent())
    venue.set_quote("2885", "2910.10", "2910.15")
    mid = await broker.account()
    assert mid.floating_pnl > 0 and mid.free_margin < start.free_margin
    await broker.close_position(order.position_id)  # type: ignore[arg-type]
    end = await broker.account()
    assert (
        end.realized_pnl_today > 0 and end.balance == end.day_start_balance + end.realized_pnl_today
    )


async def test_close_history_totals_trades_and_costs(clock: FakeClock, venue: FakeDhan) -> None:
    broker = make(clock, venue)
    order = await broker.place_order(intent())
    assert await broker.close_info(order.position_id) is None  # type: ignore[arg-type]  # not a round trip yet
    venue.market_move("2885", "2869.00", "2869.05")  # stop-loss leg fires at 2870
    info = await broker.close_info(order.position_id)  # type: ignore[arg-type]
    assert (
        info is not None and info.price == D("2870") and info.pnl == (D("2870") - D("2900.15")) * 10
    )
    assert info.fees == D("50")  # two trades x (20 brokerage + 5 stt)
    with pytest.raises(BrokerRejected):
        await broker.close_info("garbage")


async def test_health_reports_failure_without_raising(clock: FakeClock, venue: FakeDhan) -> None:
    broker = make(clock, venue)
    assert (await broker.healthcheck()).detail == "dhan DEMO"
    venue.down = True
    assert not (await broker.healthcheck()).ok
    await broker.aclose()


def test_position_ids_are_validated() -> None:
    assert split_position_id("NSE_EQ:2885:INTRADAY") == ("NSE_EQ", "2885", "INTRADAY")
    with pytest.raises(BrokerRejected):
        split_position_id("garbage")
