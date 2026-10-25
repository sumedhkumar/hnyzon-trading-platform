"""FR-M7-12: only verified, trade-only, correctly-badged accounts can be linked."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.brokers.base import StaticCredentials
from app.brokers.bybit import TESTNET, BybitBroker
from app.brokers.dhan import SANDBOX_URL, DhanBroker
from app.brokers.errors import BrokerAuthError, EnvironmentMismatchError
from app.brokers.linking import link_broker
from app.brokers.mt5 import Mt5Broker
from app.brokers.paper import PaperBroker
from app.brokers.registry import BrokerRegistry
from app.core.clock import FakeClock
from app.core.enums import Environment, Venue
from app.data.providers.dhan import DhanProvider, DhanScripMaster
from tests.fakes import FakeKeyVault, ManualFeed
from tests.venues.bybit_venue import KEY, SECRET, FakeBybit
from tests.venues.dhan_venue import CLIENT_ID, TOKEN, FakeDhan
from tests.venues.mt5_venue import FakeMt5


def bybit(clock: FakeClock, venue: FakeBybit) -> BybitBroker:
    return BybitBroker(
        clock, StaticCredentials(api_key=KEY, api_secret=SECRET), environment=Environment.DEMO, base_url=TESTNET,
        transport=venue.transport(),
    )  # fmt: skip


async def test_a_trade_only_bybit_key_links_and_the_link_is_recorded(clock: FakeClock) -> None:
    registry = BrokerRegistry()
    log: list[tuple[str, dict]] = []

    async def record(action: str, data: dict) -> None:
        log.append((action, data))

    result = await link_broker(
        registry,
        "bybit-1",
        bybit(clock, FakeBybit(clock)),
        Venue.BYBIT,
        Environment.DEMO,
        record=record,
    )
    assert registry.get("bybit-1").account_ref == "bybit-****5432" == result.handle.account_ref
    assert log == [
        (
            "broker.link",
            {
                "key": "bybit-1",
                "venue": "bybit",
                "environment": "DEMO",
                "account": "bybit-****5432",
                "attested_trade_only": False,
            },
        )
    ]


async def test_a_withdraw_capable_key_is_never_linked(clock: FakeClock) -> None:
    venue = FakeBybit(clock)
    venue.permissions = {"ContractTrade": ["Order"], "Wallet": ["Withdraw"]}
    registry = BrokerRegistry()
    with pytest.raises(BrokerAuthError, match=r"(?i)withdraw"):
        await link_broker(registry, "b", bybit(clock, venue), Venue.BYBIT, Environment.DEMO)
    assert registry.all() == []


async def test_venues_that_cannot_be_inspected_need_an_attestation(clock: FakeClock) -> None:
    registry = BrokerRegistry()
    mt5 = Mt5Broker(clock, environment=Environment.DEMO, mt5_module=FakeMt5(clock))
    with pytest.raises(BrokerAuthError, match=r"(?i)withdraw"):
        await link_broker(registry, "mt5-1", mt5, Venue.MT5, Environment.DEMO)
    log: list[dict] = []

    async def record(action: str, data: dict) -> None:
        log.append(data)

    result = await link_broker(
        registry, "mt5-1", mt5, Venue.MT5, Environment.DEMO, attest_trade_only=True, record=record
    )
    assert result.handle.account_ref == "mt5-****2345" and log[0]["attested_trade_only"] is True


async def test_the_declared_environment_must_match_the_account(clock: FakeClock) -> None:
    mt5 = Mt5Broker(clock, environment=Environment.LIVE, mt5_module=FakeMt5(clock, demo=True))
    with pytest.raises(EnvironmentMismatchError):
        await link_broker(
            BrokerRegistry(),
            "x",
            mt5,
            Venue.MT5,
            Environment.LIVE,
            attest_trade_only=True,
            live_acknowledged=True,
        )


async def test_live_needs_its_own_acknowledgement(clock: FakeClock) -> None:
    mt5 = Mt5Broker(clock, environment=Environment.LIVE, mt5_module=FakeMt5(clock, demo=False))
    registry = BrokerRegistry()
    with pytest.raises(BrokerAuthError, match=r"(?i)acknowledg"):
        await link_broker(
            registry, "live", mt5, Venue.MT5, Environment.LIVE, attest_trade_only=True
        )
    await link_broker(
        registry,
        "live",
        mt5,
        Venue.MT5,
        Environment.LIVE,
        attest_trade_only=True,
        live_acknowledged=True,
    )
    assert registry.get("live").environment is Environment.LIVE


async def test_adapters_that_cannot_verify_are_refused(clock: FakeClock) -> None:
    paper = PaperBroker(clock, ManualFeed(clock))
    with pytest.raises(BrokerAuthError, match="cannot verify"):
        await link_broker(
            BrokerRegistry(), "p", paper, Venue.PAPER, Environment.PAPER, attest_trade_only=True
        )


async def test_dhan_links_carry_the_static_ip_warning(clock: FakeClock) -> None:
    scrip = DhanScripMaster.from_csv(
        (Path(__file__).parent / "fixtures/dhan/scrip_master_compact.csv").read_text(
            encoding="utf-8"
        )
    )
    dhan = DhanBroker(
        clock, StaticCredentials(access_token=TOKEN, client_id=CLIENT_ID),
        DhanProvider(clock, FakeKeyVault(), scrip_master=scrip), environment=Environment.DEMO,
        base_url=SANDBOX_URL, transport=FakeDhan(clock).transport(),
    )  # fmt: skip
    result = await link_broker(
        BrokerRegistry(), "dhan-1", dhan, Venue.DHAN, Environment.DEMO, attest_trade_only=True
    )
    assert any("static IP" in w for w in result.warnings)
