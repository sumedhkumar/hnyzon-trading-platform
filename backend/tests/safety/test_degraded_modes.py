"""PRD section 6 "Availability": LLM down -> skip or rules_only per setting; data down -> block; plus broker / database failures that must never become an order."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from app.brokers.paper import Fault
from app.data.calendar import CalendarService
from app.data.errors import DataError
from app.data.providers.demo import DemoProvider
from app.llm.errors import LLMError
from app.llm.fake import FakeLLM
from app.platform.db import models as m
from app.platform.db.session import Database
from tests.pipe_rig import script
from tests.safety.conftest import count, no_orders_anywhere
from tests.stack_rig import TENANT, Rig, make_rig


async def strategy_with(rig: Rig, **config: Any) -> str:
    """The first-minutes setup (allow gold, bind a skill, start paper trading) with extra strategy config."""
    await rig.put(
        "/api/v1/settings/limits",
        {
            "changes": {
                "allowed_instruments": ["XAUUSD"],
                "allowed_sessions": [],
                "max_open_positions": 5,
                "max_positions_per_instrument": 4,
            }
        },
        expect=200,
    )
    created = await rig.post(
        "/api/v1/strategies",
        {"name": "gold-intraday", "instrument": "XAUUSD", "timeframe": "M15", "config": config},
        expect=201,
    )
    await rig.post("/api/v1/skills/seed-library", {}, expect=200)
    await rig.post(
        f"/api/v1/strategies/{created['id']}/skills", {"slug": "smc-intraday"}, expect=200
    )
    await rig.post(f"/api/v1/strategies/{created['id']}/state", {"to": "paper"}, expect=200)
    return str(created["id"])


async def test_s07_when_the_ai_is_down_the_default_is_to_skip_and_say_so(rig: Rig) -> None:
    rig.llm.fail["judge"] = LLMError("provider outage")
    sid = await strategy_with(rig)
    await rig.fire(sid)
    decision = await rig.latest_decision()
    assert decision["status"] == "ai_unavailable" and decision["execute"]["can_execute"] is False
    assert await no_orders_anywhere(rig)


async def test_s07b_with_the_rules_only_setting_the_signal_still_has_to_pass_the_risk_engine_and_a_person(
    rig: Rig,
) -> None:
    rig.llm.fail["judge"] = LLMError("provider outage")
    sid = await strategy_with(rig, agents={"judge_fallback": "rules_only"})
    await rig.fire(sid)
    decision = await rig.latest_decision()
    assert (
        decision["status"] == "ai_unavailable" and decision["take"] is True
    )  # the plain rules signal, forwarded and flagged
    assert (
        decision["risk"]["action"] in ("approve", "reduce")
        and decision["risk"]["requires_manual_confirm"] is True
    )
    assert await no_orders_anywhere(rig)


async def test_s08_when_market_data_is_down_the_trigger_is_blocked_before_any_model_is_paid(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(self: Any, *args: object, **kwargs: object) -> Any:
        raise DataError("provider down", missing_input="ohlcv")

    sid = await strategy_with(rig)
    monkeypatch.setattr(DemoProvider, "ohlcv", down)
    await rig.fire(sid)
    decision = await rig.latest_decision()
    assert decision["status"] == "blocked" and "market data unavailable" in str(decision)
    assert rig.llm.requests == []  # nothing was spent on a decision that could not be verified
    assert await no_orders_anywhere(rig)


async def test_s09_a_dead_calendar_feed_is_visible_in_the_decision_and_never_means_zero_event_risk(
    rig: Rig,
) -> None:
    class DownFeed:
        name = "down"

        async def events(self, *args: object, **kwargs: object) -> list[Any]:
            raise DataError("feed down", missing_input="calendar")

    rig.stack.pipeline._d.calendar = CalendarService(DownFeed(), rig.clock)  # type: ignore[arg-type]
    sid = await strategy_with(rig)
    await rig.fire(sid)
    macro = next(r.prompt for r in rig.llm.requests if r.agent == "macro")
    assert "event risk is UNKNOWN, not zero" in macro
    decision = await rig.latest_decision()
    assert decision["risk"]["requires_manual_confirm"] is True  # unknown risk still needs a person


async def test_s10_a_database_failure_while_recording_the_order_means_no_order_is_sent(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = await strategy_with(rig)
    await rig.fire(sid)
    decision = await rig.latest_decision()

    async def broken(*args: object, **kwargs: object) -> Any:
        raise RuntimeError("database is down")

    monkeypatch.setattr(rig.stack.exec_store, "create_intent", broken)
    placed: list[Any] = []
    original = rig.stack.paper.place_order

    async def spy(intent: Any) -> Any:
        placed.append(intent)
        return await original(intent)

    rig.stack.paper.place_order = spy  # type: ignore[method-assign]
    with contextlib.suppress(
        RuntimeError
    ):  # the request fails; what matters is that nothing was sent
        await rig.client.post(f"/api/v1/decisions/{decision['id']}/confirm", json={})
    assert placed == [], "an order reached the venue although it could not be recorded first"
    assert await count(rig, m.FillRow) == 0


async def test_s11_a_lost_reply_after_the_order_was_sent_is_resolved_without_sending_a_second_order(
    rig: Rig,
) -> None:
    """Reliability: a network drop mid-order leaves the order UNKNOWN; the reconciler finds it at the venue instead of re-sending."""
    sid = await strategy_with(rig)
    await rig.fire(sid)
    decision = await rig.latest_decision()
    rig.stack.paper.inject_fault(Fault.UNKNOWN_AFTER_SEND)
    result = await rig.client.post(f"/api/v1/decisions/{decision['id']}/confirm", json={})
    assert result.status_code in (200, 202, 409), result.text
    await rig.post("/api/v1/reconciliation/run", {}, expect=200)
    async with rig.stack.db.session(TENANT) as s:
        intents = (await s.execute(select(m.OrderIntentRow))).scalars().all()
    assert len(intents) == 1
    venue_positions = await rig.stack.paper.positions()
    assert len(venue_positions) <= 1  # one order exists at the venue, never two


async def test_s12_a_broker_that_rejects_the_order_leaves_no_position_and_says_why(
    rig: Rig,
) -> None:
    sid = await strategy_with(rig)
    await rig.fire(sid)
    decision = await rig.latest_decision()
    rig.stack.paper.inject_fault(Fault.REJECT)
    response = await rig.client.post(f"/api/v1/decisions/{decision['id']}/confirm", json={})
    assert response.status_code in (200, 409, 422), response.text
    assert (await rig.get("/api/v1/positions"))["items"] == []


async def test_s13_the_ai_provider_failing_mid_run_still_yields_a_recorded_decision_not_a_crash(
    sqlite_db: Database, tmp_path: Path
) -> None:
    llm = FakeLLM(script(), model_fast="claude-sonnet-5-5", model_deep="claude-opus-5-5")
    async with make_rig(sqlite_db, tmp_path, llm=llm) as rig:
        llm.fail_next.extend([LLMError("blip")] * 3)
        sid = await strategy_with(rig)
        await rig.fire(sid)
        decision = await rig.latest_decision()
        assert (
            decision["id"] and decision["reason_chain"]
        )  # the failure is part of the explained record
