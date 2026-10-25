"""The Protocols are satisfiable and the shared fakes conform (used by Modules 2-8)."""

from __future__ import annotations

import pytest

from app.core.clock import FakeClock, SequentialIdGenerator, SystemClock, UuidGenerator
from app.core.interfaces import (
    Broker,
    Clock,
    IdGenerator,
    KeyVault,
    LLMProvider,
    MarketDataProvider,
    Notifier,
)
from app.core.models.ops import LLMRequest, Notification
from tests import builders as b
from tests.fakes import FakeBroker, FakeKeyVault, FakeLLM, FakeMarketData, FakeNotifier


@pytest.mark.parametrize(
    ("obj", "proto"),
    [
        (SystemClock(), Clock),
        (FakeClock(), Clock),
        (UuidGenerator(), IdGenerator),
        (SequentialIdGenerator(), IdGenerator),
        (FakeMarketData(), MarketDataProvider),
        (FakeBroker(), Broker),
        (FakeLLM(), LLMProvider),
        (FakeKeyVault(), KeyVault),
        (FakeNotifier(), Notifier),
    ],
)
def test_conforms_to_protocol(obj: object, proto: type) -> None:
    assert isinstance(obj, proto)


async def test_fake_market_data_is_point_in_time() -> None:
    early = b.candle(time=b.T0)
    from datetime import timedelta

    late = b.candle(time=b.T0 + timedelta(hours=1))
    md = FakeMarketData([early, late])
    assert len(await md.ohlcv("XAUUSD", "M15", 10)) == 2
    assert await md.ohlcv("XAUUSD", "M15", 10, as_of=b.T0) == [early]  # no look-ahead


async def test_fake_broker_records_orders_and_closes_tagged() -> None:
    broker = FakeBroker()
    order = await broker.place_order(b.order_intent())
    assert order.qty == b.order_intent().qty and len(broker.placed) == 1
    assert (await broker.healthcheck()).ok


async def test_fake_llm_scripted_and_tiered() -> None:
    llm = FakeLLM(["a", "b"])
    r1 = await llm.complete(LLMRequest(tier="fast", system="s", prompt="p"))
    r2 = await llm.complete(LLMRequest(tier="deep", system="s", prompt="p"))
    assert (r1.text, r2.text, r2.model_id) == ("a", "b", "fake-deep")
    assert r1.cost_usd is None  # unpriced, never silently zero (FR-M3-08)


async def test_fake_vault_and_notifier() -> None:
    v = FakeKeyVault()
    await v.put_secret("k", "s")
    assert await v.get_secret("k") == "s"
    await v.revoke("k")
    with pytest.raises(KeyError):
        await v.get_secret("k")
    n = FakeNotifier()
    await n.send(Notification(event_type="x", title="t", body="b"))
    assert len(n.sent) == 1
