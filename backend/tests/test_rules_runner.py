"""Rule storage, the bar-close runner into the trigger engine, and the rules-only baseline (FR-M5-03/04/06)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, text, update

from app.core.clock import FakeClock, SequentialIdGenerator
from app.core.config import load_settings
from app.core.enums import Side
from app.core.models import Candle, InstrumentSpec
from app.pipeline.baseline import BaselineResolver, pnl_for, walk_forward
from app.platform.db import models as m
from app.platform.db.session import Database
from app.platform.kv import InMemoryKV
from app.rules.repository import EXAMPLES_DIR, RuleError, RuleRepository
from app.rules.runner import RuleRunner
from app.rules.sandbox import RuleSandbox
from app.triggers.runtime import build_runtime
from tests.pipe_rig import NOW, STRATEGY, TENANT, PipeRig

D = Decimal
ALWAYS_BUY = "def evaluate(s):\n    return Signal('buy', 'always')\n"


# ---- repository ----------------------------------------------------------------------------------------------
@pytest.fixture
async def repo(sqlite_db: Database, clock: FakeClock) -> RuleRepository:
    async with sqlite_db.session(TENANT) as s:
        s.add(m.Tenant(id=TENANT, name="t", created_at=clock.now()))
    return RuleRepository(sqlite_db, clock, SequentialIdGenerator(1000))


async def test_rules_are_versioned_and_immutable(repo: RuleRepository, sqlite_db: Database) -> None:
    v1 = await repo.add(TENANT, "always-buy", ALWAYS_BUY, author="user:1")
    v2 = await repo.add(TENANT, "always-buy", ALWAYS_BUY + "# v2\n", author="user:1")
    assert (v1.version, v2.version) == (1, 2) and v1.source_hash != v2.source_hash
    assert (await repo.get(TENANT, "always-buy")).version == 2 and (
        await repo.get(TENANT, "always-buy", 1)
    ).source == ALWAYS_BUY
    for stmt in ("UPDATE rule_module SET source = 'x'", "DELETE FROM rule_module"):
        with pytest.raises(Exception, match="append-only"):
            async with sqlite_db.admin_session() as s:
                await s.execute(text(stmt))


async def test_unsafe_rules_and_bad_slugs_are_never_stored(repo: RuleRepository) -> None:
    with pytest.raises(RuleError, match="import of 'os'"):
        await repo.add(TENANT, "evil", "import os\ndef evaluate(s): return None", author="u")
    with pytest.raises(RuleError, match="slug"):
        await repo.add(TENANT, "Bad Slug!", ALWAYS_BUY, author="u")
    with pytest.raises(RuleError, match="does not exist"):
        await repo.get(TENANT, "evil")
    with pytest.raises(RuleError):
        await repo.get(TENANT, "always-buy", 7)


async def test_the_three_examples_install_once(repo: RuleRepository) -> None:
    created = await repo.install_examples(TENANT)
    assert (
        created == ["ema-cross", "rsi-threshold", "session-breakout"]
        and await repo.install_examples(TENANT) == []
    )
    assert len(list(EXAMPLES_DIR.glob("*.rule"))) == 3


# ---- runner -----------------------------------------------------------------------------------------------------
@pytest.fixture
async def rig(sqlite_db: Database, clock: FakeClock) -> PipeRig:
    clock.set(NOW)
    return await PipeRig(sqlite_db, clock).setup()


@pytest.fixture
def runner(rig: PipeRig, tmp_path) -> RuleRunner:  # type: ignore[no-untyped-def]
    from app.api.metrics import Metrics

    runtime = build_runtime(load_settings(), rig.db, Metrics().registry, clock=rig.clock)
    rig.runtime = runtime  # type: ignore[attr-defined]
    return RuleRunner(
        rig.db,
        RuleRepository(rig.db, rig.clock, rig.ids),
        RuleSandbox(timeout_seconds=10.0),
        rig.deps.snapshot_builder,
        runtime.ingestor,
        InMemoryKV(rig.clock),
    )


async def test_a_rule_signal_becomes_a_normal_trigger_once_per_bar(
    rig: PipeRig, runner: RuleRunner
) -> None:
    await RuleRepository(rig.db, rig.clock, rig.ids).add(
        TENANT, "always-buy", ALWAYS_BUY, author="u"
    )
    await rig.set_config({"broker_key": "paper-1", "rule": "always-buy"})
    first = await runner.run_strategy(TENANT, STRATEGY)
    assert (
        first.status == "signalled"
        and first.ingest is not None
        and first.ingest.outcome == "accepted"
    )
    assert "always-buy@1: always" in first.detail
    again = await runner.run_strategy(TENANT, STRATEGY)
    assert again.status == "no_new_bar"  # one evaluation per completed bar
    async with rig.db.session(TENANT) as s:
        (trigger,) = (await s.execute(select(m.TriggerEventRow))).scalars().all()
    assert (
        trigger.source == "rule"
        and trigger.raw["rule"] == "always-buy"
        and trigger.raw["reason"] == "always"
    )
    rig.clock.advance(minutes=15)  # the next bar
    assert (await runner.run_strategy(TENANT, STRATEGY)).status in ("signalled", "no_data")


async def test_a_rule_that_stays_quiet_leaves_no_trigger(rig: PipeRig, runner: RuleRunner) -> None:
    await RuleRepository(rig.db, rig.clock, rig.ids).add(
        TENANT, "quiet", "def evaluate(s):\n    return None\n", author="u"
    )
    await rig.set_config({"broker_key": "paper-1", "rule": "quiet"})
    assert (await runner.run_strategy(TENANT, STRATEGY)).status == "no_signal"
    assert (await rig.rows(m.TriggerEventRow)) == []


async def test_failures_are_reported_and_never_signal(rig: PipeRig, runner: RuleRunner) -> None:
    repo = RuleRepository(rig.db, rig.clock, rig.ids)
    await repo.add(TENANT, "boom", "def evaluate(s):\n    return 1 / 0\n", author="u")
    await rig.set_config({"broker_key": "paper-1", "rule": "boom"})
    run = await runner.run_strategy(TENANT, STRATEGY)
    assert (
        run.status == "error"
        and "ZeroDivisionError" in run.detail
        and await rig.rows(m.TriggerEventRow) == []
    )
    await rig.set_config({"broker_key": "paper-1", "rule": "missing"})
    rig.clock.advance(minutes=15)
    assert (await runner.run_strategy(TENANT, STRATEGY)).status == "error"


async def test_runner_edge_cases(rig: PipeRig, runner: RuleRunner) -> None:
    assert (await runner.run_strategy(TENANT, STRATEGY)).status == "no_rule"
    assert (await runner.run_strategy(TENANT, uuid.UUID(int=5))).detail == "unknown strategy"
    await rig.set_config({"rule": "x", "bogus": 1})
    bad = await runner.run_strategy(TENANT, STRATEGY)
    assert bad.status == "error" and "bogus" in bad.detail
    await rig.set_config({"broker_key": "paper-1", "rule": "x"})
    rig.clock.advance(days=5)  # market closed / data stale
    assert (await runner.run_strategy(TENANT, STRATEGY)).status in ("no_data", "error")


# ---- baseline: the pipeline stores it, the resolver measures it ---------------------------------------------------------------
async def test_every_directional_trigger_stores_the_rules_only_counterfactual_even_when_the_ai_declines(
    rig: PipeRig,
) -> None:
    from app.llm.fake import FakeLLM
    from tests.pipe_rig import judge_json, script

    rig.llm = FakeLLM(
        script(judge_json(take=False, direction=None, confidence=10)),
        model_fast="claude-sonnet-5-5",
        model_deep="claude-opus-5-5",
    )
    rig.deps.llm = rig.llm
    event = await rig.event()
    await rig.pipeline.process(event, rig.ctx())
    (decision,) = await rig.rows(m.DecisionRow)
    assert decision.take is False
    (base,) = await rig.rows(m.BaselineResultRow)
    assert base.decision_id == decision.id and base.would_take is True and base.direction == "buy"
    assert (
        base.size
        and base.sl
        and base.tp
        and base.entry_price
        and base.risk_amount
        and base.instrument == "XAUUSD"
        and base.timeframe == "M15"
    )
    assert (
        base.strategy_id == STRATEGY and base.result is None and base.opened_at == rig.clock.now()
    )
    assert any(
        line.startswith("baseline: rules-only would take") for line in decision.verdict["trace"]
    )


async def test_a_vetoed_baseline_is_recorded_with_its_reasons(rig: PipeRig) -> None:
    from app.risk.limits import RiskLimits
    from app.risk.limits_policy import LimitsRecord

    await rig.limits_repo._save(
        TENANT,
        "tenant",
        LimitsRecord(effective=RiskLimits(allowed_instruments=("EURUSD",))),
        rig.clock.now(),
    )
    await rig.pipeline.process(await rig.event(), rig.ctx())
    (base,) = await rig.rows(m.BaselineResultRow)
    assert (
        base.would_take is False
        and base.size is None
        and any("instrument_whitelist" in r for r in base.reasons)
    )


async def test_no_baseline_without_a_direction_or_a_broker(rig: PipeRig) -> None:
    await rig.pipeline.process(await rig.event(direction=None), rig.ctx())
    assert await rig.rows(m.BaselineResultRow) == []
    await rig.set_config({})
    await rig.pipeline.process(await rig.event(), rig.ctx())
    assert await rig.rows(m.BaselineResultRow) == []


# ---- the price-path walk (pure) --------------------------------------------------------------------------------------------------
TF = timedelta(minutes=15)
T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)


def bar(i: int, o: float, h: float, low: float, c: float) -> Candle:
    return Candle(
        time=T0 + TF * i,
        open=D(str(o)),
        high=D(str(h)),
        low=D(str(low)),
        close=D(str(c)),
        volume=D(1),
    )


HOLD = timedelta(hours=12)


def test_a_long_hits_its_target_or_its_stop() -> None:
    win = walk_forward(
        Side.BUY,
        D(100),
        D(95),
        D(110),
        [bar(0, 100, 103, 99, 102), bar(1, 102, 111, 101, 109)],
        T0,
        HOLD,
        TF,
    )
    assert win is not None and (win.reason, win.price) == ("tp", D(110)) and win.time == T0 + TF * 2
    loss = walk_forward(Side.BUY, D(100), D(95), D(110), [bar(0, 100, 101, 94, 96)], T0, HOLD, TF)
    assert loss is not None and (loss.reason, loss.price) == ("sl", D(95))


def test_a_short_is_the_mirror() -> None:
    win = walk_forward(Side.SELL, D(100), D(105), D(90), [bar(0, 100, 101, 89, 91)], T0, HOLD, TF)
    assert win is not None and (win.reason, win.price) == ("tp", D(90))
    loss = walk_forward(Side.SELL, D(100), D(105), D(90), [bar(0, 100, 106, 99, 104)], T0, HOLD, TF)
    assert loss is not None and (loss.reason, loss.price) == ("sl", D(105))


def test_a_bar_touching_both_levels_counts_as_the_stop() -> None:
    both = walk_forward(Side.BUY, D(100), D(95), D(110), [bar(0, 100, 111, 94, 100)], T0, HOLD, TF)
    assert both is not None and both.reason == "sl"


def test_a_gap_through_the_stop_fills_at_the_worse_open() -> None:
    gap = walk_forward(Side.BUY, D(100), D(95), D(110), [bar(0, 90, 92, 88, 91)], T0, HOLD, TF)
    assert gap is not None and gap.price == D(90)
    gap_short = walk_forward(
        Side.SELL, D(100), D(105), D(90), [bar(0, 112, 113, 110, 111)], T0, HOLD, TF
    )
    assert gap_short is not None and gap_short.price == D(112)


def test_trades_with_no_target_time_out_and_open_trades_stay_open() -> None:
    bars = [bar(i, 100, 101, 99, 100) for i in range(60)]
    timed = walk_forward(Side.BUY, D(100), D(95), None, bars, T0, timedelta(hours=1), TF)
    assert timed is not None and timed.reason == "time" and timed.time == T0 + TF * 4
    assert walk_forward(Side.BUY, D(100), D(95), D(110), bars[:3], T0, HOLD, TF) is None
    assert walk_forward(Side.BUY, D(100), D(95), D(110), [], T0, HOLD, TF) is None


def test_pnl_uses_the_instrument_conventions() -> None:
    from app.core.enums import Venue
    from app.core.instruments import InstrumentMaster

    spec: InstrumentSpec = InstrumentMaster.from_yaml().resolve(
        "XAUUSD", Venue.MT5
    )  # tick 0.01, tick value 1 per lot
    assert pnl_for(Side.BUY, D(2000), D(2010), D("0.1"), spec) == D(100)
    assert pnl_for(Side.SELL, D(2000), D(2010), D("0.1"), spec) == D(-100)


# ---- resolver -----------------------------------------------------------------------------------------------------------------------
class ScriptedProvider:
    name = "scripted"
    execution_grade = True

    def __init__(self, bars: list[Candle]) -> None:
        self.bars = bars

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> list[Candle]:
        return [b for b in self.bars if b.time + TF <= (as_of or NOW)]


async def seed_baseline(
    rig: PipeRig,
    *,
    side: str = "buy",
    entry: str = "100",
    sl: str = "95",
    tp: str | None = "110",
    opened: datetime = T0,
) -> uuid.UUID:
    event = await rig.event()
    did = uuid.uuid4()
    async with rig.db.session(TENANT) as s:
        s.add(
            m.DecisionRow(
                id=did,
                tenant_id=TENANT,
                trigger_id=event.id,
                strategy_id=STRATEGY,
                take=False,
                created_at=opened,
            )
        )
        await s.flush()
        s.add(m.BaselineResultRow(id=uuid.uuid4(), tenant_id=TENANT, decision_id=did, would_take=True, direction=side, size=D("0.1"), sl=D(sl),
                                  tp=D(tp) if tp else None, strategy_id=STRATEGY, instrument="XAUUSD", timeframe="M15",
                                  entry_price=D(entry), risk_amount=D(50), opened_at=opened, reasons=[]))  # fmt: skip
    return did


async def resolver(rig: PipeRig, bars: list[Candle], **kw) -> BaselineResolver:  # type: ignore[no-untyped-def]
    async def spec_for(instrument: str) -> InstrumentSpec:
        return await rig.broker.instrument_spec(instrument)

    return BaselineResolver(rig.db, rig.clock, ScriptedProvider(bars), spec_for, **kw)  # type: ignore[arg-type]


async def test_the_resolver_closes_a_hypothetical_trade_from_the_real_price_path(
    rig: PipeRig,
) -> None:
    did = await seed_baseline(rig)
    rig.clock.set(T0 + timedelta(hours=2))
    res = await resolver(rig, [bar(0, 100, 104, 99, 103), bar(1, 103, 111, 102, 110)])
    assert await res.resolve_open(TENANT) == 1
    (row,) = [r for r in await rig.rows(m.BaselineResultRow) if r.decision_id == did]
    assert row.exit_reason == "tp" and row.exit_price == D(110) and row.result == "win"
    assert (
        row.pnl == D(100)  # (110 - 100) / 0.01 ticks * $1 per tick per lot * 0.1 lots
    )  # (110-100)/0.01*1*0.1
    assert (
        row.r_multiple == (row.pnl / D(50)).quantize(D("0.0001")) and row.resolved_at == T0 + TF * 2
    )
    assert await res.resolve_open(TENANT) == 0  # idempotent


async def test_losers_and_still_open_trades(rig: PipeRig) -> None:
    await seed_baseline(rig)
    rig.clock.set(T0 + timedelta(hours=1))
    loss = await resolver(rig, [bar(0, 100, 101, 94, 96)])
    assert await loss.resolve_open(TENANT) == 1
    (row,) = await rig.rows(m.BaselineResultRow)
    assert row.result == "loss" and row.r_multiple < 0 and row.exit_reason == "sl"

    other = await seed_baseline(rig, entry="200", sl="190", tp="220")
    waiting = await resolver(rig, [bar(0, 200, 201, 199, 200)])
    assert await waiting.resolve_open(TENANT) == 0
    row2 = next(r for r in await rig.rows(m.BaselineResultRow) if r.decision_id == other)
    assert row2.resolved_at is None and row2.result is None


async def test_fees_can_be_charged_so_the_comparison_with_the_ai_is_fair(rig: PipeRig) -> None:
    await seed_baseline(rig)
    rig.clock.set(T0 + timedelta(hours=1))
    res = await resolver(
        rig, [bar(0, 100, 111, 99, 110)], fee_fn=lambda entry, exit_, size, spec: D(20)
    )
    await res.resolve_open(TENANT)
    (row,) = await rig.rows(m.BaselineResultRow)
    assert (
        row.pnl
        == pnl_for(Side.BUY, D(100), D(110), D("0.1"), await rig.broker.instrument_spec("XAUUSD"))
        - 20
    )


async def test_incomplete_rows_and_declined_baselines_are_skipped(rig: PipeRig) -> None:
    did = await seed_baseline(rig)
    async with rig.db.session(TENANT) as s:
        await s.execute(
            update(m.BaselineResultRow)
            .where(m.BaselineResultRow.decision_id == did)
            .values(entry_price=None)
        )
    res = await resolver(rig, [bar(0, 100, 111, 99, 110)])
    rig.clock.set(T0 + timedelta(hours=1))
    assert await res.resolve_open(TENANT) == 0
