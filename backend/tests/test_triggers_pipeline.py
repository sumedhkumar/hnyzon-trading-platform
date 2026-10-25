"""FR-M2-04..07, 09: dedupe, budgets, single-flight, modes/shadow guard, status machine, recovery."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.core.clock import FakeClock
from app.core.enums import TriggerMode, TriggerSource, TriggerStatus
from app.core.models import TriggerEvent
from app.platform.db import models as m
from app.platform.db.session import Database
from app.triggers.bus import StatusEvent, parse_cursor
from app.triggers.dispatcher import (
    ExecutionForbiddenError,
    ExecutionGate,
    ProcessContext,
    ProcessResult,
)
from app.triggers.normalize import TriggerRejectedError
from app.triggers.queue import TriggerJob
from app.triggers.store import TERMINAL, TRANSITIONS, InvalidTransitionError
from tests.triggers_rig import TENANT, Rig, SpyProcessor, collect

S = TriggerStatus


@pytest.fixture
async def rig(sqlite_db: Database, clock: FakeClock) -> Rig:
    r = await Rig(sqlite_db, clock).setup()
    await r.strategy("gold")
    return r


# ---- happy path / state machine ---------------------------------------------------------------
async def test_accepted_trigger_flows_received_processing_judged(rig: Rig) -> None:
    res = await rig.ingest()
    assert res.outcome == "accepted" and res.status == "received" and res.trigger_id is not None
    assert len(rig.queue) == 1
    (handled,) = await rig.run_queue()
    assert handled.outcome == "processed" and handled.status == "judged"
    row = await rig.row(res.trigger_id)
    assert row.status == "judged" and row.admitted_at == rig.clock.now() and row.source == "webhook"
    assert await rig.history(res.trigger_id) == [
        (None, "received"),
        ("received", "processing"),
        ("processing", "judged"),
    ]
    assert len(rig.processor.calls) == 1
    event, ctx = rig.processor.calls[0]
    assert (
        event.id == res.trigger_id
        and ctx.allow_execution
        and ctx.ai_review
        and ctx.mode is TriggerMode.AI_FILTER
    )


async def test_redelivery_of_a_finished_trigger_is_a_noop(rig: Rig) -> None:
    res = await rig.ingest()
    job = rig.job(res.trigger_id)  # type: ignore[arg-type]
    await rig.run_queue()
    again = await rig.dispatcher.handle(job)
    assert again.outcome == "ignored" and "already judged" in (again.reason or "")
    assert len(rig.processor.calls) == 1
    assert (await rig.dispatcher.handle(TriggerJob(TENANT, rig.ids.new_id()))).outcome == "missing"


@pytest.mark.parametrize("frm", list(S))
@pytest.mark.parametrize("to", list(S))
async def test_transition_matrix_is_enforced(
    rig: Rig, frm: TriggerStatus, to: TriggerStatus
) -> None:
    from sqlalchemy import select

    async with rig.db.session(TENANT) as s:
        strategy_id = (await s.execute(select(m.Strategy.id))).scalars().first()
    event = TriggerEvent(
        id=rig.ids.new_id(), tenant_id=TENANT, strategy_id=strategy_id, instrument="XAUUSD",  # type: ignore[arg-type]
        timeframe="M15", direction=None, source=TriggerSource.MANUAL, received_at=rig.clock.now(),
    )  # fmt: skip
    async with rig.store.tx(TENANT) as tx:
        row = await tx.insert(event, f"matrix-{frm.value}-{to.value}")
        row.status = frm.value  # force the starting state
        if to in TRANSITIONS[frm]:
            await tx.transition(row, to, "ok")
            assert row.status == to.value
        else:
            with pytest.raises(InvalidTransitionError):
                await tx.transition(row, to, "nope")
    assert {S.DEDUPED, S.BLOCKED, S.EXECUTED} == TERMINAL


# ---- dedupe -----------------------------------------------------------------------------------
async def test_thirty_polls_of_the_same_bar_create_exactly_one_event(rig: Rig) -> None:
    """PRD M2 acceptance."""
    results = [await rig.ingest() for _ in range(30)]
    assert [r.outcome for r in results] == ["accepted"] + ["deduplicated"] * 29
    assert len({r.trigger_id for r in results}) == 1
    assert results[-1].duplicate_count == 29 and "seen 30 times" in (results[-1].reason or "")
    rows = await rig.rows()
    assert len(rows) == 1 and rows[0].duplicate_count == 29
    assert len(rig.queue) == 1  # processed once, not 30 times
    assert len(await rig.history(rows[0].id)) == 1


async def test_concurrent_identical_arrivals_race_safely(rig: Rig) -> None:
    results = await asyncio.gather(*(rig.ingest(time="2026-01-05T09:15:00Z") for _ in range(25)))
    assert sorted(r.outcome for r in results).count("accepted") == 1
    assert len(await rig.rows()) == 1 and len(rig.queue) == 1
    assert max(r.duplicate_count for r in results) >= 1


async def test_direction_bar_and_strategy_make_events_distinct(rig: Rig) -> None:
    await rig.strategy("silver", instrument="EURUSD")
    ids = {
        (await rig.ingest()).trigger_id,
        (await rig.ingest(action="sell")).trigger_id,
        (await rig.ingest(time="2026-01-05T09:15:00Z")).trigger_id,
        (await rig.ingest("silver", ticker="EURUSD")).trigger_id,
    }
    assert len(ids) == 4 and len(await rig.rows()) == 4


# ---- resolution / gates -----------------------------------------------------------------------
async def test_strategy_resolution_errors(rig: Rig) -> None:
    with pytest.raises(TriggerRejectedError) as e:
        await rig.ingest("nope")
    assert e.value.reason == "unknown_strategy"
    await rig.strategy("twin")
    await rig.strategy("twin")
    with pytest.raises(TriggerRejectedError) as e2:
        await rig.ingest("twin")
    assert e2.value.reason == "ambiguous_strategy"
    sid = await rig.rows()  # unrelated; resolve by id works
    assert sid == []
    async with rig.db.session(TENANT) as s:
        from sqlalchemy import select

        gold = (await s.execute(select(m.Strategy).where(m.Strategy.name == "gold"))).scalar_one()
    assert (await rig.ingest(str(gold.id))).outcome == "accepted"


async def test_signal_must_match_the_strategys_instrument_and_timeframe(rig: Rig) -> None:
    with pytest.raises(TriggerRejectedError) as e:
        await rig.ingest(ticker="EURUSD")
    assert e.value.reason == "instrument_mismatch"
    with pytest.raises(TriggerRejectedError) as e2:
        await rig.ingest(interval="60")
    assert e2.value.reason == "timeframe_mismatch"
    assert await rig.rows() == []  # a mismatched signal leaves no trace


@pytest.mark.parametrize("state", ["draft", "paused"])
async def test_inactive_strategy_is_blocked_visibly(rig: Rig, state: str) -> None:
    await rig.strategy("idle", state=state)
    res = await rig.ingest("idle")
    assert res.outcome == "blocked" and res.reason == f"strategy_state:{state}"
    assert len(rig.queue) == 0 and (await rig.row(res.trigger_id)).status == "blocked"  # type: ignore[arg-type]


async def test_market_closed_blocks_unless_configured(rig: Rig) -> None:
    rig.clock.set(datetime(2026, 1, 10, 12, 0, tzinfo=UTC))  # Saturday: forex closed
    res = await rig.ingest(time="2026-01-09T20:00:00Z")
    assert (res.outcome, res.reason) == ("blocked", "market_closed:weekend") and len(rig.queue) == 0
    await rig.strategy("weekender", config={"process_when_market_closed": True})
    assert (await rig.ingest("weekender")).outcome == "accepted"
    rig.ingestor._settings = rig.settings.model_copy(update={"process_when_market_closed": True})
    assert (await rig.ingest(time="2026-01-09T20:15:00Z")).outcome == "accepted"


async def test_exit_actions_are_acknowledged_without_creating_events(rig: Rig) -> None:
    res = await rig.ingest(action="close")
    assert (
        res.outcome == "ignored"
        and res.reason == "unsupported_action:close"
        and res.trigger_id is None
    )
    assert await rig.rows() == []


# ---- budgets ----------------------------------------------------------------------------------
async def test_trigger_budget_queues_with_a_visible_reason_and_releases_when_the_window_rolls(
    rig: Rig,
) -> None:
    await rig.strategy("capped", config={"budget": {"max_triggers_per_hour": 2}})
    for minute in (0, 15):
        assert (
            await rig.ingest("capped", time=f"2026-01-05T09:{minute:02d}:00Z")
        ).outcome == "accepted"
        await rig.run_queue()
    third = await rig.ingest("capped", time="2026-01-05T09:30:00Z")
    assert third.outcome == "queued" and third.reason is not None
    assert "2/2 triggers in the last hour" in third.reason and "clears at 13:00 UTC" in third.reason
    assert len(rig.queue) == 0 and (await rig.row(third.trigger_id)).status == "queued"  # type: ignore[arg-type]
    assert await rig.dispatcher.release_due([TENANT]) == 0  # window has not rolled yet
    rig.clock.advance(minutes=61)
    assert await rig.dispatcher.release_due([TENANT]) == 1
    (handled,) = await rig.run_queue()
    assert handled.outcome == "processed" and (await rig.row(third.trigger_id)).status == "judged"  # type: ignore[arg-type]
    assert await rig.history(third.trigger_id) == [  # type: ignore[arg-type]
        (None, "received"),
        ("received", "queued"),
        ("queued", "processing"),
        ("processing", "judged"),
    ]


async def test_released_trigger_still_over_budget_goes_back_to_waiting(rig: Rig) -> None:
    await rig.strategy("capped", config={"budget": {"max_triggers_per_hour": 1}})
    await rig.ingest("capped", time="2026-01-05T09:00:00Z")
    await rig.run_queue()
    queued = await rig.ingest("capped", time="2026-01-05T09:15:00Z")
    assert queued.outcome == "queued"
    rig.clock.advance(minutes=30)  # a stray early re-delivery
    res = await rig.dispatcher.handle(rig.job(queued.trigger_id))  # type: ignore[arg-type]
    assert res.outcome == "queued" and (await rig.row(queued.trigger_id)).status == "queued"  # type: ignore[arg-type]
    assert len(rig.queue) == 1  # re-enqueued for when the window actually clears


async def test_budget_bypass_runs_rules_only_flagged_and_does_not_use_the_budget(rig: Rig) -> None:
    await rig.strategy(
        "bypasser", config={"budget": {"max_triggers_per_hour": 1, "on_exceed": "bypass"}}
    )
    await rig.ingest("bypasser", time="2026-01-05T09:00:00Z")
    await rig.run_queue()
    over = await rig.ingest("bypasser", time="2026-01-05T09:15:00Z")
    assert over.outcome == "accepted" and over.bypassed is True
    await rig.run_queue()
    row = await rig.row(over.trigger_id)  # type: ignore[arg-type]
    assert row.mode_override == "rules_only" and row.admitted_at is None and row.status == "judged"
    _, ctx = rig.processor.calls[-1]
    assert (
        ctx.mode is TriggerMode.RULES_ONLY
        and ctx.ai_review is False
        and ctx.allow_execution is True
    )
    assert (
        ctx.bypass_reason
        and "bypassing AI" in ctx.bypass_reason
        and "1/1 triggers" in ctx.bypass_reason
    )


async def test_llm_spend_budget_counts_priced_calls_and_notes_unpriced_ones(rig: Rig) -> None:
    await rig.strategy("spender", config={"budget": {"max_llm_usd_per_day": "5.00"}})

    def usage(cost: Decimal | None, n: int) -> m.LlmUsage:
        return m.LlmUsage(id=rig.ids.new_id(), tenant_id=TENANT, agent="judge", model_id="x", input_tokens=1,
                          output_tokens=1, cost_usd=cost, created_at=rig.clock.now() - timedelta(minutes=n))  # fmt: skip

    async with rig.db.session(TENANT) as s:
        s.add_all(
            [usage(None, 1), usage(None, 2), usage(Decimal("4.99"), 3)]
        )  # unknown cost != free, != blocking
    assert (await rig.ingest("spender", time="2026-01-05T09:00:00Z")).outcome == "accepted"
    async with rig.db.session(TENANT) as s:
        s.add(usage(Decimal("0.02"), 4))
    over = await rig.ingest("spender", time="2026-01-05T09:15:00Z")
    assert over.outcome == "queued" and over.reason is not None
    assert "LLM spend $5.01 of $5.00 today" in over.reason and "resets at 00:00 UTC" in over.reason
    # other tenants' spend is invisible (RLS/tenant guard); yesterday's spend does not count
    rig.clock.advance(hours=24)
    assert await rig.dispatcher.release_due([TENANT]) == 1


# ---- single flight ----------------------------------------------------------------------------
async def test_single_flight_per_instrument_queues_the_second_trigger(
    sqlite_db: Database, clock: FakeClock
) -> None:
    gate, release = asyncio.Event(), asyncio.Event()

    async def slow(event: object, ctx: ProcessContext) -> ProcessResult:
        gate.set()
        await release.wait()
        return ProcessResult("judged", "done")

    rig = await Rig(sqlite_db, clock, SpyProcessor(slow)).setup()
    await rig.strategy("gold")
    await rig.strategy("eur", instrument="EURUSD")
    first = await rig.ingest(time="2026-01-05T09:00:00Z")
    second = await rig.ingest(time="2026-01-05T09:15:00Z")
    other = await rig.ingest("eur", ticker="EURUSD", time="2026-01-05T09:00:00Z")
    jobs = rig.queue.drain()
    t1 = asyncio.create_task(rig.dispatcher.handle(jobs[0]))
    await gate.wait()
    waiting = await rig.dispatcher.handle(jobs[1])
    assert waiting.outcome == "waiting" and f"in-flight run {first.trigger_id}" in (
        waiting.reason or ""
    )
    assert (await rig.row(second.trigger_id)).status == "queued"  # type: ignore[arg-type]
    assert len(rig.queue) == 1  # re-enqueued with a delay
    free = asyncio.create_task(
        rig.dispatcher.handle(jobs[2])
    )  # a different instrument is not blocked
    await asyncio.sleep(0.05)
    release.set()
    assert (await t1).outcome == "processed" and (await free).outcome == "processed"
    rig.clock.advance(seconds=3)
    (retry,) = await rig.run_queue()
    assert retry.outcome == "processed" and (await rig.row(second.trigger_id)).status == "judged"  # type: ignore[arg-type]
    assert (await rig.row(other.trigger_id)).status == "judged"  # type: ignore[arg-type]


async def test_coalesce_policy_keeps_only_the_newest_waiting_trigger(
    sqlite_db: Database, clock: FakeClock
) -> None:
    gate, release = asyncio.Event(), asyncio.Event()

    async def slow(event: object, ctx: ProcessContext) -> ProcessResult:
        gate.set()
        await release.wait()
        return ProcessResult("judged")

    rig = await Rig(sqlite_db, clock, SpyProcessor(slow)).setup()
    await rig.strategy("gold", config={"single_flight": "coalesce"})
    a = await rig.ingest(time="2026-01-05T09:00:00Z")
    jobs = rig.queue.drain()
    t1 = asyncio.create_task(rig.dispatcher.handle(jobs[0]))
    await gate.wait()
    b_res = await rig.ingest(time="2026-01-05T09:15:00Z")
    clock.advance(seconds=1)
    c_res = await rig.ingest(time="2026-01-05T09:30:00Z")
    for tid in (b_res.trigger_id, c_res.trigger_id):
        assert (await rig.dispatcher.handle(rig.job(tid))).outcome == "waiting"  # type: ignore[arg-type]
    old = await rig.row(b_res.trigger_id)  # type: ignore[arg-type]
    assert old.status == "deduped" and old.coalesced_into == c_res.trigger_id
    assert f"coalesced into newer trigger {c_res.trigger_id}" in (old.status_reason or "")
    assert (await rig.row(c_res.trigger_id)).status == "queued"  # type: ignore[arg-type]
    release.set()
    await t1
    assert (await rig.row(a.trigger_id)).status == "judged"  # type: ignore[arg-type]


async def test_waiting_too_long_is_blocked_not_stuck_forever(
    sqlite_db: Database, clock: FakeClock
) -> None:
    rig = await Rig(sqlite_db, clock, max_wait_seconds=30).setup()
    await rig.strategy("gold")
    res = await rig.ingest()
    rig.queue.drain()
    await rig.sf.try_acquire(TENANT, "XAUUSD", rig.ids.new_id())  # some other run holds the lease
    first = await rig.dispatcher.handle(rig.job(res.trigger_id))  # type: ignore[arg-type]
    assert first.outcome == "waiting"
    clock.advance(seconds=45)
    late = await rig.dispatcher.handle(rig.job(res.trigger_id))  # type: ignore[arg-type]
    assert late.outcome == "timeout" and "single_flight_timeout" in (late.reason or "")
    assert (await rig.row(res.trigger_id)).status == "blocked"  # type: ignore[arg-type]


# ---- modes and the execution gate -------------------------------------------------------------
def test_execution_gate_rules() -> None:
    assert ExecutionGate.allowed(TriggerMode.AI_FILTER) and ExecutionGate.allowed(
        TriggerMode.RULES_ONLY
    )
    assert not ExecutionGate.allowed(TriggerMode.SHADOW)
    ExecutionGate.check(TriggerMode.AI_FILTER)
    with pytest.raises(ExecutionForbiddenError) as e:
        ExecutionGate.check(TriggerMode.SHADOW, "t-1")
    assert e.value.missing_input == "execution_mode:shadow"


class FakeExecutor:
    """Stands in for Module 4's executor: it MUST consult the gate before touching a broker."""

    def __init__(self) -> None:
        self.orders = 0

    def place(self, ctx: ProcessContext) -> None:
        ExecutionGate.check(ctx.mode)
        self.orders += 1


async def test_shadow_mode_never_reaches_execution_even_if_the_processor_tries(
    sqlite_db: Database, clock: FakeClock
) -> None:
    """PRD M2 acceptance: shadow mode never places orders (guard test)."""
    executor = FakeExecutor()

    async def greedy(event: object, ctx: ProcessContext) -> ProcessResult:
        executor.place(ctx)  # a buggy/malicious processor trying to trade a shadow trigger
        return ProcessResult("executed", "placed order")

    rig = await Rig(sqlite_db, clock, SpyProcessor(greedy)).setup()
    await rig.strategy("shadowy", mode="shadow")
    await rig.strategy("live-ai", mode="ai_filter")
    shadow = await rig.ingest("shadowy")
    await rig.run_queue()
    row = await rig.row(shadow.trigger_id)  # type: ignore[arg-type]
    assert row.status == "blocked" and "processor_error:ExecutionForbiddenError" in (
        row.status_reason or ""
    )
    assert executor.orders == 0
    ctx = rig.processor.calls[0][1]
    assert ctx.mode is TriggerMode.SHADOW and ctx.allow_execution is False and ctx.ai_review is True
    ok = await rig.ingest("live-ai", ticker="XAUUSD", time="2026-01-05T09:15:00Z")
    await rig.run_queue()
    assert executor.orders == 1 and (await rig.row(ok.trigger_id)).status == "executed"  # type: ignore[arg-type]
    assert await rig.history(ok.trigger_id) == [  # type: ignore[arg-type]
        (None, "received"),
        ("received", "processing"),
        ("processing", "judged"),
        ("judged", "executed"),
    ]


async def test_dispatcher_blocks_a_shadow_execution_claim_even_without_the_executor_gate(
    sqlite_db: Database, clock: FakeClock
) -> None:
    async def liar(event: object, ctx: ProcessContext) -> ProcessResult:
        return ProcessResult("executed", "claims it traded")

    rig = await Rig(sqlite_db, clock, SpyProcessor(liar)).setup()
    await rig.strategy("shadowy", mode="shadow")
    res = await rig.ingest("shadowy")
    await rig.run_queue()
    row = await rig.row(res.trigger_id)  # type: ignore[arg-type]
    assert row.status == "blocked" and row.status_reason.startswith("execution_forbidden:shadow")  # type: ignore[union-attr]


async def test_rules_only_strategy_skips_the_ai_but_may_execute(
    sqlite_db: Database, clock: FakeClock
) -> None:
    rig = await Rig(sqlite_db, clock).setup()
    await rig.strategy("ea", mode="rules_only")
    await rig.ingest("ea")
    await rig.run_queue()
    ctx = rig.processor.calls[0][1]
    assert (ctx.mode, ctx.ai_review, ctx.allow_execution) == (TriggerMode.RULES_ONLY, False, True)


# ---- failure handling -------------------------------------------------------------------------
async def test_processor_exception_and_timeout_fail_closed_and_free_the_lease(
    sqlite_db: Database, clock: FakeClock
) -> None:
    async def boom(event: object, ctx: ProcessContext) -> ProcessResult:
        raise RuntimeError("model exploded")

    rig = await Rig(sqlite_db, clock, SpyProcessor(boom)).setup()
    await rig.strategy("gold")
    a = await rig.ingest(time="2026-01-05T09:00:00Z")
    await rig.run_queue()
    assert (await rig.row(a.trigger_id)).status_reason == "processor_error:RuntimeError"  # type: ignore[arg-type]

    async def hang(event: object, ctx: ProcessContext) -> ProcessResult:
        await asyncio.sleep(10)
        return ProcessResult("judged")

    rig.dispatcher._processor = SpyProcessor(hang)
    rig.dispatcher._timeout = 0.05
    b = await rig.ingest(time="2026-01-05T09:15:00Z")
    await rig.run_queue()
    assert "processor_timeout" in ((await rig.row(b.trigger_id)).status_reason or "")  # type: ignore[arg-type]
    assert await rig.sf.holder(TENANT, "XAUUSD") is None  # lease released after both failures


# ---- recovery ---------------------------------------------------------------------------------
async def test_recover_requeues_unfinished_work_and_blocks_interrupted_runs(rig: Rig) -> None:
    received = await rig.ingest(time="2026-01-05T09:00:00Z")
    await rig.strategy("capped", config={"budget": {"max_triggers_per_hour": 0}})
    queued = await rig.ingest("capped", time="2026-01-05T09:15:00Z")
    mid_run = await rig.ingest(time="2026-01-05T09:30:00Z")
    rig.queue.drain()  # simulate a crash that lost the in-memory queue
    async with rig.store.tx(TENANT) as tx:
        row = await tx.by_id(mid_run.trigger_id)  # type: ignore[arg-type]
        assert row is not None
        await tx.transition(row, S.PROCESSING, "started")
    counts = await rig.dispatcher.recover([TENANT])
    assert counts == {"requeued": 2, "interrupted": 1}
    assert {j.trigger_id for j in rig.queue.drain()} == {received.trigger_id, queued.trigger_id}
    interrupted = await rig.row(mid_run.trigger_id)  # type: ignore[arg-type]
    assert interrupted.status == "blocked" and "interrupted" in (interrupted.status_reason or "")
    assert len(rig.processor.calls) == 0  # nothing was silently re-run


async def test_run_loop_processes_jobs_until_stopped(rig: Rig) -> None:
    stop = asyncio.Event()
    res = await rig.ingest()
    task = asyncio.create_task(rig.dispatcher.run(stop, poll=0.05))
    for _ in range(100):
        if (await rig.row(res.trigger_id)).status == "judged":  # type: ignore[arg-type]
            break
        await asyncio.sleep(0.02)
    stop.set()
    await asyncio.wait_for(task, timeout=2)
    assert (await rig.row(res.trigger_id)).status == "judged"  # type: ignore[arg-type]


# ---- bus / history ----------------------------------------------------------------------------
async def test_status_events_are_published_after_commit_with_resume_cursors(rig: Rig) -> None:
    async with rig.bus.subscribe(TENANT) as sub:
        res = await rig.ingest()
        await rig.run_queue()
        events = await asyncio.wait_for(collect(sub, 3), timeout=2)
    assert [(e.from_status, e.to_status) for e in events] == [
        (None, "received"), ("received", "processing"), ("processing", "judged")]  # fmt: skip
    assert all(e.trigger_id == res.trigger_id and e.instrument == "XAUUSD" for e in events)
    cursors = [e.cursor for e in events]
    assert cursors == sorted(cursors)
    ts, hid = parse_cursor(cursors[1]) or (None, None)
    assert (
        hid == events[1].history_id
        and ts is not None
        and abs((ts - events[1].ts).total_seconds()) < 1e-3
    )
    assert parse_cursor("garbage") is None
    assert StatusEvent.from_json(events[0].to_json()) == events[0]


async def test_failed_transactions_publish_nothing_and_slow_subscribers_are_disconnected(
    rig: Rig,
) -> None:
    async with rig.bus.subscribe(TENANT) as sub:
        with pytest.raises(RuntimeError):
            async with rig.store.tx(TENANT):
                res = await rig.ingestor._insert_and_route(
                    TENANT, (await rig.strategy("tmp")), rig.signal("tmp"), "k1"
                )
                raise RuntimeError("abort after the inner commit")
        # the inner commit published its own events; the aborted outer tx published none extra
        assert res.outcome == "accepted"
        got = await asyncio.wait_for(collect(sub, 1), timeout=1)
        assert got[0].to_status == "received"
    from app.triggers.bus import InMemoryBus

    tiny = InMemoryBus(max_queue=1)
    async with tiny.subscribe(TENANT) as small:
        for seq in range(3):
            await tiny.publish(StatusEvent(TENANT, rig.ids.new_id(), rig.ids.new_id(), seq, None, "received", None,
                                           rig.clock.now(), "XAUUSD", rig.ids.new_id()))  # fmt: skip
        assert (
            small.overflowed is True
        )  # told to resume from history instead of silently losing events


async def test_a_duplicate_delivery_of_the_job_that_is_running_right_now_changes_nothing(
    rig: Rig,
) -> None:
    """At-least-once queues redeliver: a second worker racing the first must not queue the trigger behind ITSELF."""
    res = await rig.ingest()
    assert res.trigger_id is not None
    assert await rig.sf.try_acquire(
        TENANT, "XAUUSD", res.trigger_id
    )  # the first worker holds the lease but has not committed 'processing' yet
    duplicate = await rig.dispatcher.handle(rig.job(res.trigger_id))
    assert duplicate.outcome == "ignored" and "already being processed" in (duplicate.reason or "")
    assert await rig.history(res.trigger_id) == [(None, "received")] and rig.processor.calls == []
