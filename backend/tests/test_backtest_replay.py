"""Module 6 Part C: a week of history through the SAME pipeline, reproducible with the LLM cache, look-ahead-safe."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import select

from app.backtest.cache import CachedLLM, CacheMissError, prompt_hash
from app.backtest.costs import Mt5Fee
from app.backtest.replay import (
    LLM_BACKTEST_CAVEAT,
    ClockGuardedProvider,
    ReplayEngine,
    ReplayFeed,
    bar_path,
)
from app.core.clock import FakeClock, SequentialIdGenerator
from app.core.models.ops import LLMRequest
from app.data.errors import LookAheadError
from app.llm.errors import LLMUnavailable
from app.llm.fake import FakeLLM
from app.platform.db import models as m
from app.platform.db.session import Database
from tests.pipe_rig import STRATEGY, TENANT
from tests.replay_rig import (
    MODELS,
    WEEK_END,
    WEEK_START,
    ListProvider,
    Replay,
    answers,
    fresh_db,
    seed_cache_tenant,
)

D = Decimal


@pytest.fixture
async def cache_db(sqlite_db: Database) -> Database:
    await seed_cache_tenant(sqlite_db, FakeClock())
    return sqlite_db


class Exploder:
    """An LLM that must never be called (proves a strict replay is served entirely from the cache)."""

    name = "exploder"

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, request: LLMRequest):  # type: ignore[no-untyped-def]
        self.calls += 1
        raise LLMUnavailable("the model must not be called during a strict replay")


# ---- DoD: one week reproduces identical decisions twice ---------------------------------------------------------------------
async def test_a_week_replays_identically_twice_when_the_cache_is_on(
    tmp_path: Path, cache_db: Database
) -> None:
    first_db, second_db = await fresh_db(tmp_path, "one"), await fresh_db(tmp_path, "two")
    first = await (await Replay(first_db, cache_db).setup()).run()
    assert first.bars > 400 and first.triggers == 15 and len(first.decisions) == 15
    assert (
        any(d.executed for d in first.decisions) and first.metrics.trades >= 3
    )  # real positions opened AND closed by the bars
    assert first.cached_decisions == 0 and first.cache_misses > 0 and first.cache_hits == 0

    boom = Exploder()
    second_replay = await Replay(second_db, cache_db, inner=boom, strict=True).setup()  # type: ignore[arg-type]
    second = await second_replay.run()
    assert boom.calls == 0, "the second replay must be answered from the cache alone"
    assert second.fingerprint == first.fingerprint
    assert [d.key() for d in second.decisions] == [d.key() for d in first.decisions]
    assert second.metrics.as_dict() == first.metrics.as_dict()
    assert second.cache_misses == 0 and second.cache_hits == first.cache_misses
    # every judgment in the second run is labelled as a replay of an earlier answer, in the report AND the journal
    assert second.cached_decisions == len(second.decisions) and all(
        d.cached_judgment for d in second.decisions
    )
    async with second_db.session(TENANT) as s:
        payloads = [r.verdict for r in (await s.execute(select(m.DecisionRow))).scalars()]
    assert all(
        "cached_judgment" in p and any("CACHED JUDGMENT" in line for line in p["trace"])
        for p in payloads
    )
    assert second.as_dict()["caveat"] == LLM_BACKTEST_CAVEAT
    for db in (first_db, second_db):
        await db.dispose()


async def test_without_the_cache_a_different_model_run_gives_different_decisions(
    tmp_path: Path, cache_db: Database
) -> None:
    """The control for the test above: the agreement comes from the cache, not from a deterministic fake."""
    first_db, other_db = await fresh_db(tmp_path, "one"), await fresh_db(tmp_path, "other")
    other_cache = await fresh_db(tmp_path, "othercache")
    await seed_cache_tenant(other_cache, FakeClock())
    two_days = WEEK_START + timedelta(days=2)
    first = await (await Replay(first_db, cache_db).setup()).run(two_days)
    drifting = FakeLLM(answers(offset=3), model_fast=MODELS["fast"], model_deep=MODELS["deep"])
    other = await (await Replay(other_db, other_cache, inner=drifting).setup()).run(two_days)
    assert other.fingerprint != first.fingerprint
    for db in (first_db, other_db, other_cache):
        await db.dispose()


async def test_a_strict_replay_with_nothing_recorded_fails_closed_and_trades_nothing(
    tmp_path: Path, cache_db: Database
) -> None:
    db = await fresh_db(tmp_path, "strict")
    boom = Exploder()
    replay = await Replay(db, cache_db, inner=boom, strict=True, signal_days=1).setup()  # type: ignore[arg-type]
    report = await replay.run()
    assert boom.calls == 0 and not any(d.executed for d in report.decisions)
    assert report.decisions and all(
        not d.take for d in report.decisions
    )  # no AI answer => skipped, never guessed
    assert replay.rig.broker.calls == []
    await db.dispose()


# ---- the market actually moves: stops and targets fire inside the replayed bars ---------------------------------------------------
async def one_trade(tmp_path: Path, cache_db: Database, *, direction_up: bool, name: str):  # type: ignore[no-untyped-def]
    db = await fresh_db(tmp_path, name)
    provider = ListProvider()
    replay = Replay(db, cache_db, provider=provider, signal_days=1, signal_hours=(8,))
    await replay.setup()
    signal_bar = WEEK_START + timedelta(hours=8)
    base = next(b.close for b in provider.bars if b.time == signal_bar - timedelta(minutes=15))
    step = D("2.5") if direction_up else D("-2.5")
    provider.override(signal_bar, [base + step * (i + 1) for i in range(30)])
    report = await replay.run(WEEK_START + timedelta(hours=17))
    async with db.session(TENANT) as s:
        position = (await s.execute(select(m.PositionRecord))).scalars().one()
        outcome = (await s.execute(select(m.OutcomeRow))).scalars().one()
    await db.dispose()
    return report, position, outcome


async def test_a_rising_market_takes_the_profit_target_and_records_a_win(
    tmp_path: Path, cache_db: Database
) -> None:
    report, position, outcome = await one_trade(tmp_path, cache_db, direction_up=True, name="up")
    assert position.close_reason == "tp" and position.status == "closed" and outcome.result == "win"
    assert D("1.5") < outcome.r_multiple < D("2.1") and report.metrics.wins == 1


async def test_a_falling_market_hits_the_stop_and_records_a_loss_slightly_worse_than_minus_one(
    tmp_path: Path, cache_db: Database
) -> None:
    report, position, outcome = await one_trade(tmp_path, cache_db, direction_up=False, name="down")
    assert position.close_reason == "sl" and outcome.result == "loss"
    assert (
        D("-1.6") < outcome.r_multiple < D("-1.0")
    )  # costs and slippage make it worse than a clean -1R
    assert report.metrics.losses == 1


async def test_the_baseline_resolves_on_the_same_bars_so_the_ai_can_be_compared(
    tmp_path: Path, cache_db: Database
) -> None:
    report, _, _ = await one_trade(tmp_path, cache_db, direction_up=True, name="base")
    assert report.ab is not None and report.ab.baseline.trades == 1 and report.ab.ai.trades == 1


async def test_costs_are_part_of_the_replayed_result(tmp_path: Path, cache_db: Database) -> None:
    db = await fresh_db(tmp_path, "mt5")
    provider = ListProvider()
    replay = Replay(
        db, cache_db, provider=provider, signal_days=1, signal_hours=(8,), fee_fn=Mt5Fee().fee
    )
    await replay.setup()
    base = next(
        b.close for b in provider.bars if b.time == WEEK_START + timedelta(hours=7, minutes=45)
    )
    provider.override(
        WEEK_START + timedelta(hours=8), [base + D("2.5") * (i + 1) for i in range(30)]
    )
    await replay.run(WEEK_START + timedelta(hours=17))
    async with db.session(TENANT) as s:
        position = (await s.execute(select(m.PositionRecord))).scalars().one()
        outcome = (await s.execute(select(m.OutcomeRow))).scalars().one()
    assert outcome.fees == position.qty * D("3.5") * 2  # entry + exit commission, per lot
    await db.dispose()


# ---- rules as the trigger source (FR-M5-06) -------------------------------------------------------------------------------------------
RULE_AT_EIGHT = """
def evaluate(snapshot):
    if snapshot.candles[-1].time[11:16] == "07:45":
        return Signal("buy", "the 08:00 bar opens")
    return None
"""


async def test_a_sandboxed_rule_is_replayed_like_any_other_trigger_source(
    tmp_path: Path, cache_db: Database
) -> None:
    from app.backtest.replay import rule_signals
    from app.platform.kv import InMemoryKV
    from app.rules.repository import RuleRepository
    from app.rules.runner import RuleRunner
    from app.rules.sandbox import RuleSandbox

    db = await fresh_db(tmp_path, "rule")
    replay = await Replay(db, cache_db, signal_days=0).setup()
    rig = replay.rig
    await RuleRepository(db, replay.clock, rig.ids).add(
        TENANT, "eight-oclock", RULE_AT_EIGHT, author="user:1"
    )
    await rig.set_config(
        {"broker_key": "paper-1", "execution_mode": "auto", "rule": "eight-oclock"}
    )
    runner = RuleRunner(
        db,
        RuleRepository(db, replay.clock, rig.ids),
        RuleSandbox(timeout_seconds=10.0),
        rig.deps.snapshot_builder,
        replay.runtime.ingestor,
        InMemoryKV(replay.clock),
    )
    report = await replay.run(
        WEEK_START + timedelta(hours=10), fire=rule_signals(runner, TENANT, STRATEGY)
    )
    assert (
        report.triggers == 1 and len(report.decisions) == 1
    )  # one bar met the rule inside the 10-hour window
    assert report.decisions[0].direction == "buy"
    async with db.session(TENANT) as s:
        trigger = (await s.execute(select(m.TriggerEventRow))).scalars().one()
    assert trigger.source == "rule"
    await db.dispose()


# ---- look-ahead guard (FR-M9-03) -----------------------------------------------------------------------------------------------
class LeakyList(ListProvider):
    """Deliberately returns the bar that is still forming and a tick from the future."""

    async def ohlcv(self, symbol, timeframe, n, *, as_of=None):  # type: ignore[no-untyped-def]
        limit = as_of or WEEK_END
        return [b for b in self.bars if b.time <= limit][
            -n:
        ]  # includes the bar that closes AFTER as_of

    async def tick(self, symbol, *, as_of=None):  # type: ignore[no-untyped-def]
        tick = await super().tick(symbol, as_of=as_of)
        return tick.model_copy(update={"time": tick.time + timedelta(minutes=5)})


async def test_a_leaking_provider_is_caught_by_the_guard(clock: FakeClock) -> None:
    clock.set(WEEK_START + timedelta(hours=8))
    guarded = ClockGuardedProvider(LeakyList(), clock)
    with pytest.raises(LookAheadError, match="closing after as_of"):
        await guarded.ohlcv("XAUUSD", "M15", 5)
    with pytest.raises(LookAheadError, match="after as_of"):
        await guarded.tick("XAUUSD")
    honest = ClockGuardedProvider(ListProvider(), clock)
    bars = await honest.ohlcv("XAUUSD", "M15", 5)
    assert (
        bars[-1].time + timedelta(minutes=15) <= clock.now()
    )  # the guard pinned the read to the replay clock
    assert (
        await honest.instrument_spec("XAUUSD")
    ).canonical == "XAUUSD" and honest.name == "pit(list)"


async def test_a_replay_on_a_leaking_provider_cannot_produce_a_trade(
    tmp_path: Path, cache_db: Database
) -> None:
    """Module 6 DoD: the leak test fails as designed - every trigger is blocked, no model money is spent, nothing is opened."""
    db = await fresh_db(tmp_path, "leak")
    replay = await Replay(db, cache_db, provider=LeakyList(), signal_days=1).setup()
    report = await replay.run(WEEK_START + timedelta(hours=18))
    assert report.decisions and all(not d.take and not d.executed for d in report.decisions)
    assert all("point_in_time" in (d.block_reason or "") for d in report.decisions)
    assert replay.inner.requests == [] and replay.rig.broker.calls == []
    await db.dispose()


# ---- engine mechanics ---------------------------------------------------------------------------------------------------------
def test_the_price_path_through_a_bar_is_pessimistic_for_the_open_side() -> None:
    from app.core.models import Candle

    bar = Candle(time=WEEK_START, open=D(10), high=D(14), low=D(8), close=D(12), volume=D(1))
    assert bar_path(bar, longs_open=True) == [
        D(10),
        D(8),
        D(14),
        D(12),
    ]  # low first: a long meets its stop before its target
    assert bar_path(bar, longs_open=False) == [D(10), D(14), D(8), D(12)]


async def test_the_feed_quotes_a_spread_stamped_with_the_replay_clock(clock: FakeClock) -> None:
    feed = ReplayFeed(clock, spread_ticks=3)
    feed.set_price("XAUUSD", D("2000.00"))
    tick = await feed.tick("XAUUSD")
    assert (tick.bid, tick.ask, tick.time) == (D("2000.00"), D("2000.03"), clock.now())
    assert (
        await feed.ohlcv("XAUUSD", "M15", 5) == []
        and (await feed.instrument_spec("XAUUSD")).canonical == "XAUUSD"
    )


async def test_the_engine_refuses_any_broker_that_is_not_the_paper_broker(
    sqlite_db: Database, clock: FakeClock
) -> None:
    async def nothing(_: object) -> list[object]:
        return []

    with pytest.raises(TypeError, match="PaperBroker"):
        ReplayEngine(db=sqlite_db, clock=clock, tenant_id=TENANT, strategy_id=TENANT, instrument="XAUUSD", timeframe="M15", bars=[], feed=ReplayFeed(clock),
                     broker=object(), fire=nothing, dispatcher=object())  # type: ignore[arg-type]  # fmt: skip


async def test_an_empty_window_is_reported_not_fabricated(
    tmp_path: Path, cache_db: Database
) -> None:
    db = await fresh_db(tmp_path, "empty")
    replay = await Replay(db, cache_db).setup()
    report = await replay.engine().run(WEEK_END + timedelta(days=30), WEEK_END + timedelta(days=31))
    assert (
        report.bars == 0
        and report.decisions == []
        and report.notes == ["no bars fall inside the requested window"]
    )
    assert report.metrics.trades == 0
    await db.dispose()


# ---- the cache itself ------------------------------------------------------------------------------------------------------------
async def test_the_cache_key_covers_the_whole_request_and_the_model(
    cache_db: Database, clock: FakeClock
) -> None:
    inner = FakeLLM("first answer", model_fast="f", model_deep="d")
    cached = CachedLLM(
        inner,
        cache_db,
        TENANT,
        clock,
        SequentialIdGenerator(10),
        model_ids={"fast": "f", "deep": "d"},
    )
    base = LLMRequest(tier="fast", system="s", prompt="p")
    a = await cached.complete(base)
    b = await cached.complete(base)
    assert (
        (a.cached, b.cached, b.cost_usd) == (False, True, D(0))
        and b.text == "first answer"
        and len(inner.requests) == 1
    )
    await cached.complete(
        base.model_copy(update={"prompt": "p2"})
    )  # any change in the prompt is a different question
    await cached.complete(base.model_copy(update={"tier": "deep"}))  # ...and so is the model
    assert len(inner.requests) == 3 and (cached.stats.hits, cached.stats.misses) == (1, 3)
    assert prompt_hash(base) == prompt_hash(base.model_copy()) and prompt_hash(base) != prompt_hash(
        base.model_copy(update={"system": "x"})
    )
    strict = CachedLLM(
        inner,
        cache_db,
        TENANT,
        clock,
        SequentialIdGenerator(20),
        model_ids={"fast": "f", "deep": "d"},
        strict=True,
    )
    assert (await strict.complete(base)).cached is True
    with pytest.raises(CacheMissError, match="never recorded"):
        await strict.complete(base.model_copy(update={"prompt": "never asked"}))
    unknown_tier = CachedLLM(
        inner, cache_db, TENANT, clock, SequentialIdGenerator(30), model_ids={"fast": "f"}
    )
    with pytest.raises(Exception, match="no model id configured"):
        await unknown_tier.complete(base.model_copy(update={"tier": "deep"}))
