"""FR-M7-03..07, M6-13: the executor is the single, idempotent, pre-flighted order path."""

from __future__ import annotations

import asyncio
import re
import time
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from app.brokers.errors import BrokerError
from app.brokers.paper import Fault
from app.core.clock import FakeClock
from app.core.enums import Environment, OrderState, RiskAction, Side, TriggerMode, Venue
from app.core.tags import SYSTEM_TAG_PREFIX, idempotency_key_for
from app.execution.lifecycle import TRANSITIONS, InvalidOrderTransitionError, check_transition
from app.platform.audit import AuditLog
from app.platform.db import models as m
from app.platform.db.session import Database
from tests.builders import order_intent
from tests.exec_rig import STRATEGY, TENANT, ExecRig, approved

D = Decimal


@pytest.fixture
async def rig(sqlite_db: Database, clock: FakeClock) -> ExecRig:
    return await ExecRig(sqlite_db, clock).setup()


async def states(rig: ExecRig, intent_id) -> list[str]:
    async with rig.db.session(TENANT) as s:
        rows = (
            await s.execute(
                select(m.OrderEvent)
                .where(m.OrderEvent.order_id == intent_id)
                .order_by(m.OrderEvent.seq)
            )
        ).scalars()
        return [r.state for r in rows]


# ---- happy path --------------------------------------------------------------------------------
async def test_approved_trade_is_sent_once_and_fully_recorded(rig: ExecRig) -> None:
    req = await rig.request()
    res = await rig.executor.execute(req)
    assert (
        res.status == "executed" and res.order is not None and res.order.state is OrderState.FILLED
    )
    assert rig.broker.calls == ["place_order"]
    assert await states(rig, res.intent_id) == ["created", "sent", "filled"]
    async with rig.db.session(TENANT) as s:
        intent = (await s.execute(select(m.OrderIntentRow))).scalar_one()
        assert intent.idempotency_key == idempotency_key_for(req.decision_id) and intent.qty == D(
            "0.10"
        )
        fill = (await s.execute(select(m.FillRow))).scalar_one()
        assert fill.qty == D("0.10") and fill.price == D("2000.31")
        pos = (await s.execute(select(m.PositionRecord))).scalar_one()
        assert (pos.status, pos.tag, pos.risk_amount, pos.sl) == (
            "open",
            f"{SYSTEM_TAG_PREFIX}{STRATEGY.hex[:8]}",
            D("82.5"),
            D("1991.75"),
        )
        assert pos.venue_position_id == res.order.position_id
        assert (await AuditLog(s, rig.clock, rig.ids).verify()).ok
        actions = [r.action for r in (await s.execute(select(m.AuditLogRow))).scalars()]
        assert "execution.executed" in actions
    (venue_pos,) = await rig.broker.positions()
    assert venue_pos.system_tagged and venue_pos.sl == D(
        "1991.75"
    )  # SL/TP were attached to the order


async def test_the_same_decision_never_produces_a_second_order(rig: ExecRig) -> None:
    req = await rig.request()
    first = await rig.executor.execute(req)
    second = await rig.executor.execute(req)
    assert (
        second.status == "duplicate"
        and second.intent_id == first.intent_id
        and second.attempts == 0
    )
    assert "state=filled" in second.reasons[0]
    assert rig.broker.calls == ["place_order"] and len(await rig.broker.positions()) == 1
    reqs = [await rig.request() for _ in range(5)]
    results = await asyncio.gather(*(rig.executor.execute(r) for r in reqs))
    assert (
        sorted(r.status for r in results).count("executed") == 5
    )  # five DIFFERENT decisions are five orders
    race = await rig.request()
    raced = await asyncio.gather(*(rig.executor.execute(race) for _ in range(6)))
    assert (
        sum(r.status == "executed" for r in raced) == 1
    )  # ... but one decision raced six times is ONE order
    assert rig.broker.calls.count("place_order") == 1 + 5 + 1


# ---- pre-flight: nothing reaches the broker ------------------------------------------------------
async def blocked(rig: ExecRig, reason: str, **kw: object) -> None:
    sent, open_before = len(rig.broker.calls), len(await rig.broker.positions())
    res = await rig.executor.execute(await rig.request(**kw))
    assert res.status == "blocked", res
    assert any(r.startswith(reason) for r in res.reasons), res.reasons
    assert len(rig.broker.calls) == sent  # NOTHING reached the broker
    assert len(await rig.broker.positions()) == open_before


async def test_shadow_mode_can_never_trade(rig: ExecRig) -> None:
    await blocked(rig, "shadow_mode", mode=TriggerMode.SHADOW)


async def test_vetoed_or_unsized_risk_decisions_are_refused(rig: ExecRig) -> None:
    veto = approved(action=RiskAction.VETO, size=D(0), sl=None)
    await blocked(rig, "risk_not_approved", risk=veto)


async def test_manual_confirmation_is_required_and_then_honoured(rig: ExecRig) -> None:
    needs = approved(requires_manual_confirm=True)
    await blocked(rig, "needs_confirmation", risk=needs)
    res = await rig.executor.execute(await rig.request(risk=needs, confirmed_by="alice"))
    assert res.status == "executed"
    async with rig.db.session(TENANT) as s:
        actors = {r.actor for r in (await s.execute(select(m.AuditLogRow))).scalars()}
        assert "alice" in actors  # the confirming human is in the audit trail


async def test_live_environment_needs_the_flag_and_authorization(
    sqlite_db: Database, clock: FakeClock
) -> None:
    from app.brokers.registry import BrokerHandle

    off = await ExecRig(sqlite_db, clock).setup()
    live = BrokerHandle("paper-1", off.broker, Venue.PAPER, Environment.LIVE, "paper-****0001")
    req = await off.request(live_authorized=True)
    assert off.executor._static_checks(req, live)[0].startswith("live_not_authorized")
    on = off
    on.settings = on.settings.model_copy(update={"live_execution_enabled": True})
    on.executor._settings = on.settings
    assert on.executor._static_checks(req, live) == []
    unauthorised = await on.request(live_authorized=False)
    assert on.executor._static_checks(unauthorised, live)[0].startswith("live_not_authorized")
    assert on.executor._static_checks(unauthorised, on.handle) == []


async def test_kill_switch_blocks_new_orders_for_the_tenant_and_for_one_strategy(
    rig: ExecRig,
) -> None:
    await rig.ks.engage(TENANT, reason="panic", actor="alice")
    await blocked(rig, "kill_switch")
    await rig.ks.release(TENANT, actor="alice", confirmation="RELEASE")
    assert (await rig.executor.execute(await rig.request())).status == "executed"
    await rig.ks.engage(TENANT, reason="only this strategy", actor="alice", scope=str(STRATEGY))
    await blocked(rig, "kill_switch")


async def test_account_identity_and_environment_must_match_the_linked_account(rig: ExecRig) -> None:
    rig.registry._handles["paper-1"] = rig.handle.__class__(
        "paper-1", rig.broker, Venue.PAPER, Environment.PAPER, "paper-****9999"
    )
    await blocked(rig, "account_identity_mismatch")
    rig.registry._handles["paper-1"] = rig.handle.__class__(
        "paper-1", rig.broker, Venue.PAPER, Environment.DEMO, "paper-****0001"
    )
    await blocked(rig, "environment_mismatch")


async def test_stale_quote_and_price_drift_block_the_order(rig: ExecRig) -> None:
    rig.feed.lag = 31
    await blocked(rig, "stale_quote")
    rig.feed.lag = 0
    rig.feed.set(
        "XAUUSD", "2003.00", "2003.30"
    )  # signal at 2000.30, stop distance 8.55 => limit 2.14
    await blocked(rig, "price_moved")
    rig.feed.set("XAUUSD", "2002.00", "2002.30")  # 2.0 away: inside the limit
    assert (await rig.executor.execute(await rig.request())).status == "executed"


async def test_broker_problems_block_instead_of_guessing(rig: ExecRig) -> None:
    rig.feed.fail = True
    await blocked(rig, "broker_error")
    rig.feed.fail = False

    from app.core.models.ops import HealthStatus

    async def bad_health() -> HealthStatus:
        return HealthStatus(ok=False, detail="maintenance", checked_at=rig.clock.now())

    rig.broker.healthcheck = bad_health  # type: ignore[method-assign]
    await blocked(rig, "broker_unhealthy")

    async def boom() -> object:
        raise RuntimeError("socket")

    rig.broker.account = boom  # type: ignore[method-assign]
    await blocked(rig, "broker_error: RuntimeError")
    res = await rig.executor.execute(await rig.request(broker_key="nope"))
    assert res.status == "blocked" and res.reasons[0].startswith("unknown_broker")


# ---- rejections and the unknown-outcome protocol -------------------------------------------------
async def test_broker_rejection_is_recorded_and_explained(rig: ExecRig) -> None:
    rig.broker.inject_fault(Fault.REJECT)
    res = await rig.executor.execute(await rig.request())
    assert (
        res.status == "rejected"
        and "disabled" in res.message
        and res.reasons == ("trading_disabled",)
    )
    assert await states(rig, res.intent_id) == ["created", "sent", "rejected"]
    async with rig.db.session(TENANT) as s:
        assert (await s.execute(select(m.PositionRecord))).first() is None
    rig.broker.inject_fault(Fault.UNAVAILABLE_BEFORE_SEND)
    down = await rig.executor.execute(await rig.request())
    assert down.status == "rejected" and down.reasons == ("broker_unavailable",)


async def test_network_drop_mid_order_resolves_by_lookup_and_never_duplicates(rig: ExecRig) -> None:
    """PRD M7 acceptance: kill the network mid-order => unknown => reconcile => no duplicate."""
    rig.broker.inject_fault(Fault.UNKNOWN_AFTER_SEND)
    req = await rig.request()
    res = await rig.executor.execute(req)
    assert res.status == "executed" and res.attempts == 1  # found by client order id
    assert await states(rig, res.intent_id) == ["created", "sent", "unknown", "filled"]
    assert rig.broker.calls == ["place_order"]  # NOT retried
    assert len(await rig.broker.positions()) == 1
    again = await rig.executor.execute(req)
    assert again.status == "duplicate" and rig.broker.calls == ["place_order"]


async def test_unknown_outcome_with_a_failing_lookup_stays_pending_and_is_never_resent(
    rig: ExecRig,
) -> None:
    rig.broker.inject_fault(Fault.UNKNOWN_AFTER_SEND)

    async def lookup_down(client_id: str) -> None:
        raise ConnectionError("broker api down")

    rig.broker.order_by_client_id = lookup_down  # type: ignore[method-assign]
    res = await rig.executor.execute(await rig.request())
    assert res.status == "unknown_pending" and "Do NOT re-send" in res.message and res.attempts == 3
    assert await states(rig, res.intent_id) == ["created", "sent", "unknown"]
    assert rig.broker.calls == ["place_order"]
    open_orders = await rig.store.open_orders(TENANT)
    assert [o.state for o in open_orders] == [OrderState.UNKNOWN]  # the reconciler's worklist


async def test_a_hanging_broker_times_out_and_a_negative_lookup_proves_nothing_was_placed(
    sqlite_db: Database, clock: FakeClock
) -> None:
    rig = await ExecRig(sqlite_db, clock).setup()
    real = rig.broker.place_order

    async def hang(intent):
        await asyncio.sleep(30)
        return await real(intent)

    rig.broker.place_order = hang  # type: ignore[method-assign]
    res = await rig.executor.execute(await rig.request())
    assert res.status == "rejected" and res.reasons == ("not_found_at_venue",)
    assert await states(rig, res.intent_id) == ["created", "sent", "unknown", "rejected"]
    assert await rig.broker.positions() == []


# ---- lifecycle ------------------------------------------------------------------------------------
@pytest.mark.parametrize("frm", [None, *OrderState])
@pytest.mark.parametrize("to", list(OrderState))
def test_order_transition_matrix(frm: OrderState | None, to: OrderState) -> None:
    if to in TRANSITIONS[frm]:
        check_transition(frm, to)
    else:
        with pytest.raises(InvalidOrderTransitionError):
            check_transition(frm, to)


async def test_partial_fill_is_tracked_and_the_position_follows(
    sqlite_db: Database, clock: FakeClock
) -> None:
    rig = await ExecRig(sqlite_db, clock).setup()
    rig.broker.config.max_fill_fraction = D("0.5")
    res = await rig.executor.execute(await rig.request())
    assert res.order is not None and res.order.state is OrderState.PARTIAL
    assert await states(rig, res.intent_id) == ["created", "sent", "partial"]
    async with rig.db.session(TENANT) as s:
        assert (await s.execute(select(m.PositionRecord.qty))).scalar_one() == D("0.05")


# ---- kill switch sweep ---------------------------------------------------------------------------
async def test_kill_switch_closes_only_system_tagged_positions_within_ten_seconds(
    rig: ExecRig,
) -> None:
    await rig.executor.execute(await rig.request())
    manual = (await rig.request()).risk
    from tests.builders import order_intent as oi

    await rig.broker.place_order(
        oi(
            instrument="XAUUSD",
            qty=D("0.10"),
            sl=D("1991.75"),
            tp=D("2016.50"),
            tags=("manual",),
            idempotency_key="manual-trade-1",
        )
    )  # the user's own trade on the same account
    assert manual is not None and len(await rig.broker.positions()) == 2
    started = time.perf_counter()
    sweep = await rig.executor.emergency_close(TENANT, reason="flash crash", actor="alice")
    assert time.perf_counter() - started < 10 and sweep.elapsed_seconds < 10
    assert len(sweep.summary.closed) == 1 and sweep.summary.failed == () and sweep.summary.complete
    assert len(sweep.summary.skipped_untagged) == 1 and sweep.brokers_failed == ()
    left = await rig.broker.positions()
    assert [p.tags for p in left] == [("manual",)]  # the user's trade is untouched
    async with rig.db.session(TENANT) as s:
        rec = (await s.execute(select(m.PositionRecord))).scalar_one()
        assert rec.status == "closed" and rec.close_reason == "kill_switch"
        actions = [
            r.action
            for r in (await s.execute(select(m.AuditLogRow).order_by(m.AuditLogRow.seq))).scalars()
        ]
        assert "kill_switch.engage" in actions and "kill_switch.sweep" in actions
    assert (
        await rig.executor.execute(await rig.request())
    ).status == "blocked"  # engaged: no new entries
    idem = await rig.executor.emergency_close(
        TENANT, reason="again", actor="bob"
    )  # pressing twice is harmless
    assert idem.summary.closed == ()


async def test_kill_switch_reports_broker_failures_instead_of_hiding_them(rig: ExecRig) -> None:
    await rig.executor.execute(await rig.request())

    async def broken() -> list:
        raise ConnectionError("down")

    rig.broker.positions = broken  # type: ignore[method-assign]
    sweep = await rig.executor.emergency_close(TENANT, reason="r", actor="a")
    assert sweep.brokers_failed == ("paper-1",) and sweep.summary.failed == (
        ("paper-1", "ConnectionError"),
    )
    assert not sweep.summary.complete
    async with rig.db.session(TENANT) as s:
        assert (
            await s.execute(select(m.PositionRecord.status))
        ).scalar_one() == "open"  # still open: truth, not hope


async def test_kill_switch_sweep_is_time_boxed(sqlite_db: Database, clock: FakeClock) -> None:
    rig = await ExecRig(sqlite_db, clock, kill_switch_timeout_seconds=0.2).setup()
    await rig.executor.execute(await rig.request())

    async def slow(tag: str) -> list:
        await asyncio.sleep(30)
        return []

    rig.broker.close_tagged = slow  # type: ignore[method-assign]
    started = time.perf_counter()
    sweep = await rig.executor.emergency_close(TENANT, reason="r", actor="a")
    assert time.perf_counter() - started < 3 and sweep.brokers_failed == ("paper-1",)
    only = await rig.executor.emergency_close(TENANT, reason="r2", actor="a", broker_keys=["other"])
    assert only.summary.closed == () and only.brokers_failed == ()


# ---- position operations -------------------------------------------------------------------------
async def test_position_operations_update_the_database_and_the_audit_trail(rig: ExecRig) -> None:
    await rig.executor.execute(await rig.request(risk=approved(size=D("0.20"))))
    (pos,) = await rig.broker.positions()
    await rig.executor.modify_stops(TENANT, "paper-1", pos.id, D("1999.00"), None, actor="alice")
    await rig.executor.reduce_position(TENANT, "paper-1", pos.id, D("0.05"), actor="alice")
    async with rig.db.session(TENANT) as s:
        rec = (await s.execute(select(m.PositionRecord))).scalar_one()
        assert rec.sl == D("1999.00") and rec.qty == D("0.15")
    await rig.executor.close_position(TENANT, "paper-1", pos.id, reason="manual", actor="alice")
    async with rig.db.session(TENANT) as s:
        assert (await s.execute(select(m.PositionRecord.status))).scalar_one() == "closed"
    with pytest.raises(BrokerError):
        await rig.executor.close_position(TENANT, "paper-1", pos.id, reason="again", actor="alice")
    held = await rig.executor.execute(await rig.request(risk=approved(size=D("0.20"))))
    assert held.order is not None
    with pytest.raises(
        BrokerError
    ) as e:  # a fully filled order cannot be cancelled: the error is typed
        await rig.executor.cancel(TENANT, "paper-1", held.order.venue_order_id or "", actor="alice")
    assert "already" in e.value.human().lower()


# ---- architecture: exactly one order call-site -----------------------------------------------------
def test_only_the_executor_calls_broker_order_methods() -> None:
    """PRD M7 acceptance: grep finds exactly one call-site per adapter order method."""
    app = Path(__file__).resolve().parents[1] / "app"
    pattern = re.compile(
        r"\b(?:broker|handle\.broker)\.(place_order|close_tagged|modify_stops|reduce_position|close_position|cancel)\("
    )
    sites: dict[str, list[str]] = {}
    for path in app.rglob("*.py"):
        for match in pattern.finditer(path.read_text(encoding="utf-8")):
            sites.setdefault(match.group(1), []).append(path.name)
    assert set(sites) == {
        "place_order",
        "close_tagged",
        "modify_stops",
        "reduce_position",
        "close_position",
        "cancel",
    }
    for method, files in sites.items():
        assert set(files) == {"executor.py"}, f"{method} is called outside the executor: {files}"
        assert len(files) == 1, f"{method} has {len(files)} call sites in the executor"


def test_idempotency_keys_are_stable_and_distinct() -> None:
    import uuid

    d = uuid.UUID(int=5)
    assert idempotency_key_for(d) == idempotency_key_for(d) == f"dec-{d.hex}"
    assert idempotency_key_for(d, 1) != idempotency_key_for(d) and Side.BUY.value == "buy"
    assert order_intent().params_origin == "risk_engine"


class _Gate:
    def __init__(self, reasons: list[str] | Exception) -> None:
        self.reasons = reasons
        self.asked: list[tuple[object, str]] = []

    async def live_blockers(self, tenant_id: object, venue: str) -> list[str]:
        self.asked.append((tenant_id, venue))
        if isinstance(self.reasons, Exception):
            raise self.reasons
        return self.reasons


async def test_the_compliance_gate_blocks_live_orders_and_fails_closed_when_unreadable(
    sqlite_db: Database, clock: FakeClock
) -> None:
    from app.brokers.registry import BrokerHandle

    rig = await ExecRig(sqlite_db, clock).setup()
    live = BrokerHandle("paper-1", rig.broker, Venue.PAPER, Environment.LIVE, "paper-****0001")
    req = await rig.request()

    gate = _Gate(
        ["accept the current terms (version 2026-10-01)", "declare the country you trade from"]
    )
    rig.executor._gate = gate  # type: ignore[assignment]
    problems = await rig.executor._live_checks(req, live)
    assert "compliance: accept the current terms (version 2026-10-01)" in problems
    assert "compliance: declare the country you trade from" in problems
    assert gate.asked == [(TENANT, "paper")]

    rig.executor._gate = _Gate(RuntimeError("db down"))  # type: ignore[assignment]
    assert "compliance: the compliance state could not be read" in await rig.executor._live_checks(
        req, live
    )

    cleared = _Gate([])
    rig.executor._gate = cleared  # type: ignore[assignment]
    assert not [p for p in await rig.executor._live_checks(req, live) if p.startswith("compliance")]
    assert not [
        p for p in await rig.executor._live_checks(req, rig.handle) if p.startswith("compliance")
    ]
    assert cleared.asked == [
        (TENANT, "paper")
    ]  # a paper/demo order never asks: nothing real is at risk
