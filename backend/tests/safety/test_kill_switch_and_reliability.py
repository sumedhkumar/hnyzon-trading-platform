"""PRD section 6: kill switch completes within 10 s; reconciler detects drift within 60 s; at-least-once delivery with dedupe; journal completeness (section 9 KPI)."""

from __future__ import annotations

import time
from decimal import Decimal

from tests.builders import order_intent
from tests.safety.conftest import no_orders_anywhere
from tests.safety.test_degraded_modes import strategy_with
from tests.stack_rig import TENANT, Rig


async def open_positions(rig: Rig, sid: str, n: int) -> None:
    for _ in range(n):
        await rig.fire(sid)
        decision = await rig.latest_decision()
        await rig.post(f"/api/v1/decisions/{decision['id']}/confirm", {}, expect=200)
        rig.clock.advance(minutes=15)  # the next signal is a new bar, not a duplicate


async def test_s14_the_kill_switch_closes_everything_within_ten_seconds_and_blocks_new_orders(
    rig: Rig,
) -> None:
    sid = await strategy_with(rig)
    await open_positions(rig, sid, 2)
    assert len((await rig.get("/api/v1/positions"))["items"]) == 2

    started = time.perf_counter()
    result = await rig.post(
        "/api/v1/kill-switch/engage", {"reason": "safety drill", "confirm": "ENGAGE"}, expect=200
    )
    elapsed = time.perf_counter() - started

    assert elapsed < 10.0, f"the kill switch took {elapsed:.1f}s (budget: 10 s)"
    assert len(result["closed"]) == 2 and result["failed"] == [] and result["brokers_failed"] == []
    assert (await rig.get("/api/v1/positions"))["items"] == []
    assert await rig.stack.paper.positions() == []  # closed at the venue, not just in our records

    await rig.fire(
        sid
    )  # a new signal after the switch: judged and recorded, but it can never become an order
    decision = await rig.latest_decision()
    assert (
        decision["execute"]["can_execute"] is False
        and "engaged by" in decision["execute"]["reasons"][0]
    )
    refused = await rig.client.post(f"/api/v1/decisions/{decision['id']}/confirm", json={})
    assert refused.status_code == 409


async def test_s15_the_kill_switch_stays_engaged_until_a_person_types_the_release_word(
    rig: Rig,
) -> None:
    await rig.post(
        "/api/v1/kill-switch/engage", {"reason": "safety drill", "confirm": "ENGAGE"}, expect=200
    )
    await rig.post("/api/v1/kill-switch/release", {"confirm": "please"}, expect=400)
    assert (await rig.get("/api/v1/kill-switch"))["engaged"] is True
    await rig.post("/api/v1/kill-switch/release", {"confirm": "RELEASE"}, expect=200)
    assert (await rig.get("/api/v1/kill-switch"))["engaged"] is False


async def test_s16_the_reconciler_notices_a_position_closed_behind_our_back(rig: Rig) -> None:
    """Reliability: drift between the broker and our records is found by the reconciler (default interval is well under 60 s)."""
    assert rig.stack.settings.reconcile_interval_seconds <= 60
    sid = await strategy_with(rig)
    await open_positions(rig, sid, 1)
    (venue_position,) = await rig.stack.paper.positions()
    await rig.stack.paper.close_position(
        venue_position.id
    )  # someone closes it in the broker's own app
    report = await rig.post("/api/v1/reconciliation/run", {}, expect=200)
    assert report["positions_closed"] == 1 or any(
        "closed" in m["detail"] for m in report["mismatches"]
    )
    assert (await rig.get("/api/v1/positions"))["items"] == []


async def test_s17_a_manual_position_at_the_venue_is_none_of_our_business_but_an_orphan_of_ours_raises_an_alert(
    rig: Rig,
) -> None:
    sid = await strategy_with(rig)
    await rig.stack.paper.place_order(
        order_intent(
            tags=("manual",),
            idempotency_key="dec-manual-0001",
            tenant_id=TENANT,
            sl=Decimal("1"),
            tp=Decimal("99999"),
        )
    )
    clean = await rig.post("/api/v1/reconciliation/run", {}, expect=200)
    assert clean["clean"] is True and clean["mismatches"] == []
    await rig.stack.paper.place_order(
        order_intent(
            tags=(f"hnyzon:{sid[:8]}",),
            idempotency_key="dec-orphan-0001",
            tenant_id=TENANT,
            sl=Decimal("1"),
            tp=Decimal("99999"),
        )
    )
    drift = await rig.post("/api/v1/reconciliation/run", {}, expect=200)
    assert [m["kind"] for m in drift["mismatches"]] == ["orphan_at_venue"] and drift[
        "clean"
    ] is False


async def test_s18_a_signal_delivered_twice_is_judged_once(rig: Rig) -> None:
    """Reliability: at-least-once delivery with dedupe."""
    sid = await strategy_with(rig)
    body = {"strategy": sid, "instrument": "XAUUSD", "timeframe": "M15", "direction": "buy"}
    first = await rig.client.post("/api/v1/triggers", json=body)
    second = await rig.client.post("/api/v1/triggers", json=body)
    assert first.status_code in (200, 202) and second.status_code in (200, 202)
    assert second.json()["outcome"] == "deduplicated"
    decisions = (await rig.get("/api/v1/decisions"))["items"]
    assert len(decisions) <= 1


async def test_s19_nearly_every_decision_has_a_complete_reason_chain(rig: Rig) -> None:
    """Product KPI (section 9): 90%+ of decisions have a complete reason chain."""
    sid = await strategy_with(rig)
    for _ in range(3):
        await rig.fire(sid)
        rig.clock.advance(minutes=15)
    health = await rig.get("/api/v1/analytics/journal-health")
    assert health["total"] == 3 and health["percent"] >= 90
    assert health["incomplete"] == []


async def test_s20_a_decision_can_be_reproduced_from_what_was_stored(rig: Rig) -> None:
    """Observability: every decision is reproducible from stored inputs (context hash, prompt version, model id)."""
    sid = await strategy_with(rig)
    await rig.fire(sid)
    decision = await rig.latest_decision()
    assert decision["prompt_version"] and decision["model_id"] and decision["context_hash"]
    replay = await rig.get(f"/api/v1/decisions/{decision['id']}/replay")
    assert replay["stages"] and replay["order"]
    assert await no_orders_anywhere(
        rig
    )  # reproducing a decision never needs, and never causes, an order


async def test_s31_quantity_drift_pauses_the_strategy_and_raises_an_alert(rig: Rig) -> None:
    """Reconciler drift -> the strategy is paused and the person is told (not just a log line)."""
    sid = await strategy_with(rig)
    await open_positions(rig, sid, 1)
    (venue_position,) = await rig.stack.paper.positions()
    smallest = Decimal("0.01")
    assert venue_position.qty > smallest
    await rig.stack.paper.reduce_position(
        venue_position.id, smallest
    )  # changed in the broker's own app
    report = await rig.post("/api/v1/reconciliation/run", {}, expect=200)
    assert report["clean"] is False and any(
        m["kind"] == "qty_mismatch" for m in report["mismatches"]
    )
    assert (await rig.get(f"/api/v1/strategies/{sid}"))["state"] == "paused"
    kinds = [
        event.data.get("event")
        for event in rig.stack.hub.recent(TENANT)
        if event.kind == "notification"
    ]
    assert "reconciliation_mismatch" in kinds
