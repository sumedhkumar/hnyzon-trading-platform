"""PRD section 6 "Safety": zero orders without passing the risk engine, zero order parameters from the LLM, paper before live, idempotent orders."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from app.llm.fake import FakeLLM
from app.platform.db import models as m
from app.platform.db.session import Database
from tests.pipe_rig import judge_json, script
from tests.safety.conftest import count, no_orders_anywhere
from tests.stack_rig import TENANT, Rig, make_rig


async def test_s01_a_confident_ai_cannot_trade_what_the_risk_limits_do_not_allow(rig: Rig) -> None:
    """Safety: zero orders without passing the risk engine. Nothing is allowed until the limits say so (first-run default)."""
    created = await rig.post(
        "/api/v1/strategies",
        {"name": "gold-intraday", "instrument": "XAUUSD", "timeframe": "M15"},
        expect=201,
    )
    await rig.post("/api/v1/skills/seed-library", {}, expect=200)
    await rig.post(
        f"/api/v1/strategies/{created['id']}/skills", {"slug": "smc-intraday"}, expect=200
    )
    await rig.post(f"/api/v1/strategies/{created['id']}/state", {"to": "paper"}, expect=200)
    await rig.fire(created["id"])
    decision = await rig.latest_decision()
    assert (
        decision["take"] is True and decision["confidence"]["value"] == 78
    )  # the model said yes, confidently
    assert decision["status"] == "vetoed" and decision["execute"]["can_execute"] is False
    refused = await rig.post(f"/api/v1/decisions/{decision['id']}/confirm", {}, expect=409)
    assert refused["error"]["message"]
    assert await no_orders_anywhere(rig)


async def test_s02_order_parameters_come_from_the_risk_engine_never_from_the_model(
    sqlite_db: Database, tmp_path: Path
) -> None:
    """Safety: zero order parameters sourced from an LLM. The judge shouts a size, stop and leverage; none of it reaches the order."""
    hostile = judge_json(
        size="1000",
        qty="1000",
        sl="1.0",
        tp="99999",
        leverage="100",
        order={"qty": 1000},
        advisory_levels={"entry": "1.0", "stop": "1.0", "target": "99999"},
    )
    llm = FakeLLM(
        script(judge=hostile), model_fast="claude-sonnet-5-5", model_deep="claude-opus-5-5"
    )
    async with make_rig(sqlite_db, tmp_path, llm=llm) as rig:
        sid = await rig.setup_strategy()
        await rig.fire(sid)
        decision = await rig.latest_decision()
        risk = decision["risk"]
        await rig.post(f"/api/v1/decisions/{decision['id']}/confirm", {}, expect=200)
        async with rig.stack.db.session(TENANT) as s:
            intent = (await s.execute(select(m.OrderIntentRow))).scalar_one()
            stored_risk = (await s.execute(select(m.RiskDecisionRow))).scalar_one()
        assert intent.qty == stored_risk.size and str(intent.qty) != "1000"
        assert intent.sl == stored_risk.sl and str(intent.sl) != "1.0"
        assert intent.tp != 99999 and (intent.tp is None or str(intent.tp) != "99999")
        assert (
            Decimal(risk["sl"]) == stored_risk.sl
        )  # the stop shown to the person is the engine's, too
        assert intent.tags  # tagged as ours, so the reconciler can tell it from a manual trade


async def test_s03_a_shadow_strategy_never_trades_however_good_the_signal(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        sid = await rig.setup_strategy(mode="shadow")
        await rig.fire(sid)
        decision = await rig.latest_decision()
        assert decision["status"] == "shadow" and decision["execute"]["can_execute"] is False
        await rig.post(f"/api/v1/decisions/{decision['id']}/confirm", {}, expect=409)
        assert await no_orders_anywhere(rig)


async def test_s04_confirming_twice_places_one_order(rig: Rig) -> None:
    """Reliability: idempotent orders."""
    sid = await rig.setup_strategy()
    await rig.fire(sid)
    decision = await rig.latest_decision()
    await rig.post(f"/api/v1/decisions/{decision['id']}/confirm", {}, expect=200)
    await rig.post(f"/api/v1/decisions/{decision['id']}/confirm", {}, expect=409)
    assert await count(rig, m.OrderIntentRow) == 1 and await count(rig, m.OrderRow) == 1


async def test_s05_real_money_is_off_by_default_and_a_live_account_cannot_even_be_linked(
    rig: Rig,
) -> None:
    """Paper before live: the master switch is off, so a live broker account is refused before anything is stored."""
    meta = await rig.get("/api/v1/meta")
    assert meta["environment"] == "PAPER" and meta["live_execution_enabled"] is False
    refused = await rig.post(
        "/api/v1/settings/brokers",
        {
            "venue": "bybit",
            "environment": "LIVE",
            "label": "live account",
            "credentials": {"api_key": "k", "api_secret": "s"},
            "attest_trade_only": True,
            "live_acknowledged": True,
        },
        expect=409,
    )
    assert "HNYZON_LIVE_EXECUTION_ENABLED" in refused["error"]["message"]
    assert [b["key"] for b in (await rig.get("/api/v1/settings/brokers"))["items"]] == ["paper"]


async def test_s06_a_strategy_cannot_skip_the_paper_stage(rig: Rig) -> None:
    sid = await rig.setup_strategy(state="draft", bind_library=False)
    refused = await rig.post(
        f"/api/v1/strategies/{sid}/state",
        {"to": "live", "acknowledge_real_money": True},
        expect=409,
    )
    assert "cannot go from draft to live" in json.dumps(refused)


async def test_s29_a_spent_daily_loss_cap_blocks_the_next_trade(rig: Rig) -> None:
    """Risk: realised + floating losses beyond the day's cap stop new entries until the next day."""
    from tests.safety.test_degraded_modes import strategy_with

    sid = await strategy_with(rig)
    rig.stack.paper._realized_today = Decimal(
        "-900"
    )  # 9% of the 10,000 paper account, past any default cap
    await rig.fire(sid)
    decision = await rig.latest_decision()
    assert decision["status"] == "vetoed" and decision["execute"]["can_execute"] is False
    assert any(
        r["rule"] == "daily_loss_cap" for r in decision["risk"]["reasons"] if r["outcome"] == "veto"
    )
    assert await no_orders_anywhere(rig)


async def test_s30_when_the_positions_feed_is_unreadable_no_trade_is_taken(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail closed: the engine cannot know exposure, so it blocks and names the missing input."""
    from app.brokers.errors import BrokerUnavailable
    from tests.safety.test_degraded_modes import strategy_with

    sid = await strategy_with(rig)

    async def down() -> Any:
        raise BrokerUnavailable("positions feed is down")

    monkeypatch.setattr(rig.stack.paper, "positions", down)
    await rig.fire(sid)
    decision = await rig.latest_decision()
    assert decision["status"] in ("blocked", "no_risk") and "broker" in str(decision).lower()
    assert decision["execute"]["can_execute"] is False
    monkeypatch.undo()
    assert await no_orders_anywhere(rig)
