"""FR-M9-05/07: walk-forward / overfit warnings and promotion rules enforced in code."""

from __future__ import annotations

import itertools
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, update

from app.backtest.promotion import (
    PromotionPolicy,
    PromotionRefused,
    StrategyLifecycle,
)
from app.backtest.walkforward import assess_overfit, split_trades, walk_forward_windows
from app.core.clock import FakeClock, SequentialIdGenerator
from app.core.config import load_settings
from app.core.enums import CalibrationStatus, Environment, StrategyState
from app.memory.analytics import AnalyticsService
from app.memory.calibration import CalibrationConfig, CalibrationService
from app.memory.metrics import TradeRecord
from app.platform.db import models as m
from app.platform.db.session import Database
from app.platform.risk_limits import TENANT_SCOPE
from app.risk.limits import RiskLimits
from app.risk.limits_policy import LimitsRecord
from tests.memory_rig import STRATEGY, T0, TENANT, Seeder
from tests.pipe_rig import NOW, PipeRig

D = Decimal


# ---- walk-forward ----------------------------------------------------------------------------------------------------
def tr(r: str, day: int) -> TradeRecord:
    opened = datetime(2026, 1, 1, 8, tzinfo=UTC) + timedelta(days=day)
    return TradeRecord(trade_id=str(uuid.uuid4()), strategy="s", instrument="XAUUSD", direction="buy", opened_at=opened, closed_at=opened + timedelta(hours=1),
                       r=D(r), pnl=D(r), fees=D(0), session=None, skill_versions=())  # fmt: skip


def test_windows_are_rolling_non_overlapping_out_of_sample_slices() -> None:
    start, end = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 5, 1, tzinfo=UTC)
    windows = walk_forward_windows(start, end, folds=3, test_fraction=D("0.3"))
    assert len(windows) == 3
    for w in windows:
        assert w.train_start < w.train_end == w.test_start < w.test_end <= end
    assert all(
        a.test_end == b.test_start for a, b in itertools.pairwise(windows)
    )  # test slices tile, never overlap
    assert windows[0].train_start == start and windows[-1].test_end == end
    for bad in ({"folds": 0}, {"test_fraction": D(0)}, {"test_fraction": D(1)}):
        with pytest.raises(ValueError):
            walk_forward_windows(start, end, **bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="after start"):
        walk_forward_windows(end, start)


def test_trades_are_split_by_the_window_they_were_opened_in() -> None:
    start, end = datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 11, tzinfo=UTC)
    (w,) = walk_forward_windows(start, end, folds=1, test_fraction=D("0.2"))
    trades = [tr("1", d) for d in range(10)]
    train, test = split_trades(trades, w)
    assert (len(train), len(test)) == (8, 2)


def test_a_strategy_that_only_works_in_sample_is_flagged() -> None:
    train = [tr("2", d) if d % 3 else tr("-1", d) for d in range(30)]  # clearly profitable
    flipped = [tr("-1", d) if d % 3 else tr("1", d) for d in range(30)]  # loses out of sample
    warned = assess_overfit(train, flipped)
    assert warned.warn and any("in-sample but" in r for r in warned.reasons)
    decayed = [tr("1.0", d) if d % 3 else tr("-1", d) for d in range(30)]
    assert any("under half" in r for r in assess_overfit(train, decayed).reasons)
    deeper = [tr("-1", d) for d in range(10)] + [tr("2", d) for d in range(10, 30)]
    assert any("drawdown" in r for r in assess_overfit(train, deeper).reasons)
    thin = assess_overfit(train, [tr("2", 1)] * 3)
    assert thin.warn and any("only 3 out-of-sample trades" in r for r in thin.reasons)
    steady = assess_overfit(train, [tr("2", d) if d % 3 else tr("-1", d) for d in range(30)])
    assert not steady.warn and steady.reasons == ()
    assert any("no out-of-sample result" in r for r in assess_overfit(train, []).reasons)


# ---- promotion -----------------------------------------------------------------------------------------------------------
async def seed_book(
    seeder: Seeder,
    n: int,
    *,
    days_apart: float = 0.5,
    win_every: int = 2,
    environment: str = "PAPER",
) -> None:
    """``n`` closed trades, spaced ``days_apart``; every ``win_every``-th one loses 1R, the rest win 2R (a profitable book)."""
    for i in range(n):
        await seeder.trade(r="-1" if i % win_every == 0 and win_every else "2", at=T0 + timedelta(days=days_apart * i), confidence=55 + (i % 4) * 10,
                           close_reason="sl" if i % win_every == 0 and win_every else "tp")  # fmt: skip
    if environment != "PAPER":
        async with seeder.db.session(TENANT) as s:
            await s.execute(update(m.PositionRecord).values(environment=environment))


@pytest.fixture
async def desk(
    sqlite_db: Database, clock: FakeClock
) -> tuple[Seeder, StrategyLifecycle, CalibrationService]:
    clock.set(T0 + timedelta(days=40))
    seeder = Seeder(sqlite_db)
    await seeder.base()
    calibration = CalibrationService(
        sqlite_db,
        clock,
        SequentialIdGenerator(61_000),
        CalibrationConfig(min_samples=30, min_buckets=2, tolerance=D("0.95")),
    )
    life = StrategyLifecycle(
        sqlite_db,
        clock,
        SequentialIdGenerator(62_000),
        AnalyticsService(sqlite_db),
        calibration,
        PromotionPolicy(),
    )
    return seeder, life, calibration


async def state(db: Database) -> str:
    async with db.session(TENANT) as s:
        return (await s.execute(select(m.Strategy.state))).scalar_one()


async def test_an_unqualified_strategy_cannot_go_live(
    desk: tuple[Seeder, StrategyLifecycle, CalibrationService], sqlite_db: Database
) -> None:
    """Module 6 DoD: promotion refuses an unqualified strategy - and says exactly why."""
    seeder, life, _ = desk
    await seeder.trade(r="1")
    with pytest.raises(PromotionRefused) as refused:
        await life.transition(
            TENANT, STRATEGY, StrategyState.LIVE, actor="user:1", acknowledge_real_money=True
        )
    names = {u.split(":")[0] for u in refused.value.unmet}
    assert names == {
        "paper_trades",
        "calibration",
    }  # everything else the single trade happens to satisfy
    assert "1 closed paper trades, need 30" in refused.value.message
    assert await state(sqlite_db) == "paper"  # nothing moved


async def test_a_strategy_that_has_earned_it_goes_live_with_a_recorded_justification(
    desk: tuple[Seeder, StrategyLifecycle, CalibrationService], sqlite_db: Database
) -> None:
    seeder, life, calibration = desk
    await seed_book(seeder, 40)
    await calibration.recompute(TENANT, STRATEGY)
    q = await life.evaluate(TENANT, STRATEGY)
    assert (
        q.qualified
        and q.unmet == ()
        and [c.name for c in q.criteria]
        == ["paper_trades", "paper_days", "drawdown", "expectancy", "calibration"]
    )
    strategy = await life.transition(
        TENANT, STRATEGY, StrategyState.LIVE, actor="user:42", acknowledge_real_money=True
    )
    assert strategy.state == "live" and await state(sqlite_db) == "live"
    async with sqlite_db.session(TENANT) as s:
        entry = (
            (
                await s.execute(
                    select(m.AuditLogRow).where(m.AuditLogRow.action == "strategy.state_changed")
                )
            )
            .scalars()
            .one()
        )
    assert (
        entry.actor == "user:42"
        and entry.before == {"state": "paper"}
        and entry.after["qualification"]["qualified"] is True
    )
    assert (
        await life.transition(
            TENANT, STRATEGY, StrategyState.LIVE, actor="user:42", acknowledge_real_money=True
        )
    ).state == "live"  # idempotent


@pytest.mark.parametrize(
    ("book", "needle"),
    [
        ({"n": 10}, "paper_trades"),
        ({"n": 40, "days_apart": 0.1, "now_days": 5}, "paper_days"),
        ({"n": 40, "win_every": 1}, "drawdown"),
        ({"n": 40, "win_every": 1}, "expectancy"),
        (
            {"n": 40, "environment": "LIVE"},
            "paper_trades",
        ),  # trades on a real account are not paper evidence
    ],
)
async def test_each_criterion_blocks_promotion_on_its_own(
    desk: tuple[Seeder, StrategyLifecycle, CalibrationService],
    clock: FakeClock,
    book: dict[str, object],
    needle: str,
) -> None:
    seeder, life, calibration = desk
    if "now_days" in book:
        clock.set(T0 + timedelta(days=int(book.pop("now_days"))))  # type: ignore[call-overload]
    await seed_book(seeder, **book)  # type: ignore[arg-type]
    await calibration.recompute(TENANT, STRATEGY)
    q = await life.evaluate(TENANT, STRATEGY)
    assert not q.qualified and any(u.startswith(needle) for u in q.unmet), q.unmet


async def test_uncalibrated_confidence_blocks_promotion_unless_the_policy_waives_it(
    desk: tuple[Seeder, StrategyLifecycle, CalibrationService],
    sqlite_db: Database,
    clock: FakeClock,
) -> None:
    seeder, life, _ = desk
    await seed_book(seeder, 40)  # never calibrated
    q = await life.evaluate(TENANT, STRATEGY)
    assert [u for u in q.unmet if u.startswith("calibration")] == [
        "calibration: AI confidence is not_calibrated"
    ]
    relaxed = StrategyLifecycle(
        sqlite_db,
        clock,
        SequentialIdGenerator(63_000),
        life._analytics,
        life._calibration,
        replace(PromotionPolicy(), require_calibration=False),
    )
    assert (await relaxed.evaluate(TENANT, STRATEGY)).qualified


async def test_only_a_person_who_acknowledges_the_risk_can_promote(
    desk: tuple[Seeder, StrategyLifecycle, CalibrationService], sqlite_db: Database
) -> None:
    seeder, life, calibration = desk
    await seed_book(seeder, 40)
    await calibration.recompute(TENANT, STRATEGY)
    for robot in ("system:scheduler", "agent:weekly-review", "llm:judge", "", "bot:x"):
        with pytest.raises(PromotionRefused, match="needs a person"):
            await life.transition(
                TENANT, STRATEGY, StrategyState.LIVE, actor=robot, acknowledge_real_money=True
            )
    with pytest.raises(PromotionRefused, match="acknowledgement"):
        await life.transition(TENANT, STRATEGY, StrategyState.LIVE, actor="user:1")
    assert await state(sqlite_db) == "paper"


async def test_the_state_machine_only_allows_sensible_moves(
    desk: tuple[Seeder, StrategyLifecycle, CalibrationService], sqlite_db: Database
) -> None:
    _, life, _ = desk
    async with sqlite_db.session(TENANT) as s:
        await s.execute(update(m.Strategy).values(state="draft"))
    with pytest.raises(PromotionRefused, match="draft to live"):
        await life.transition(
            TENANT, STRATEGY, StrategyState.LIVE, actor="user:1", acknowledge_real_money=True
        )
    await life.transition(TENANT, STRATEGY, StrategyState.PAPER, actor="user:1")
    with pytest.raises(PromotionRefused, match="paper to draft"):
        await life.transition(TENANT, STRATEGY, StrategyState.DRAFT, actor="user:1")
    with pytest.raises(PromotionRefused, match="unknown strategy"):
        await life.transition(TENANT, uuid.uuid4(), StrategyState.PAPER, actor="user:1")


async def test_moving_toward_safety_never_waits_for_a_person_or_a_qualification(
    desk: tuple[Seeder, StrategyLifecycle, CalibrationService], sqlite_db: Database
) -> None:
    _, life, _ = desk
    async with sqlite_db.session(TENANT) as s:
        await s.execute(update(m.Strategy).values(state="live"))
    await life.transition(
        TENANT, STRATEGY, StrategyState.PAUSED, actor="system:drawdown-guard"
    )  # an automatic pause
    assert await state(sqlite_db) == "paused"
    with pytest.raises(
        PromotionRefused, match="needs a person"
    ):  # resuming live is NOT automatic and is re-qualified
        await life.transition(
            TENANT, STRATEGY, StrategyState.LIVE, actor="system:cron", acknowledge_real_money=True
        )
    with pytest.raises(PromotionRefused, match="not earned"):
        await life.transition(
            TENANT, STRATEGY, StrategyState.LIVE, actor="user:1", acknowledge_real_money=True
        )
    await life.transition(TENANT, STRATEGY, StrategyState.PAPER, actor="user:1")
    async with sqlite_db.session(TENANT) as s:
        await s.execute(update(m.Strategy).values(state="live"))
    await life.transition(TENANT, STRATEGY, StrategyState.PAPER, actor="system:risk")  # demotion
    assert await state(sqlite_db) == "paper"


# ---- the second lock: the pipeline tells the executor whether the strategy is LIVE -------------------------------------------------
async def test_a_paper_strategy_cannot_trade_a_live_account_even_with_every_flag_on(
    sqlite_db: Database, clock: FakeClock
) -> None:
    clock.set(NOW)
    rig = await PipeRig(sqlite_db, clock).setup()
    await rig.set_config({"broker_key": "paper-1", "execution_mode": "auto"})
    rig.calibration.value = CalibrationStatus.CALIBRATED
    rig.broker.config.environment = Environment.LIVE
    rig.registry._handles["paper-1"] = replace(
        rig.registry.get("paper-1"), environment=Environment.LIVE
    )
    rig.executor._settings = load_settings(
        environment=Environment.LIVE,
        live_execution_enabled=True,
        auth_mode="local",
        unknown_resolve_delay_seconds=0,
    )
    live_limits = RiskLimits(
        allowed_instruments=("XAUUSD",), allowed_sessions=(), live_execution_enabled=True
    )
    await rig.limits_repo._save(
        TENANT_OF_RIG, TENANT_SCOPE, LimitsRecord(effective=live_limits), clock.now()
    )
    first = await rig.pipeline.process(await rig.event(), rig.ctx())
    assert (
        first.status == "blocked"
        and "live_not_authorized" in (first.reason or "")
        and rig.broker.calls == []
    )
    async with sqlite_db.session(TENANT_OF_RIG) as s:
        await s.execute(update(m.Strategy).values(state="live"))
    second = await rig.pipeline.process(await rig.event(), rig.ctx())
    # a LIVE strategy passes the executor's live lock; what stops it now is that the stand-in broker really is the paper broker
    assert "live_not_authorized" not in (second.reason or "") and "environment" in (
        second.reason or ""
    ), second.reason
    assert rig.broker.calls == [
        "place_order"
    ]  # it reached the broker, which refused (the first run never got that far)


from tests.pipe_rig import TENANT as TENANT_OF_RIG  # noqa: E402


async def test_promotion_to_live_is_refused_until_compliance_clears_the_venue(
    desk: tuple[Seeder, StrategyLifecycle, CalibrationService], sqlite_db: Database
) -> None:
    _, life, _ = desk

    class Gate:
        def __init__(self) -> None:
            self.reasons = ["accept the current risk disclosure (version 2026-10-01)"]
            self.asked: list[str] = []

        async def live_blockers(self, tenant_id: object, venue: str) -> list[str]:
            self.asked.append(venue)
            return self.reasons

    gate = Gate()
    life._gate = gate  # type: ignore[assignment]
    async with sqlite_db.session(TENANT) as s:
        row = (await s.execute(select(m.Strategy))).scalar_one()
        row.config = {"broker_key": "bybit-ab12cd34"}
    with pytest.raises(PromotionRefused, match="not cleared") as refused:
        await life.transition(
            TENANT, STRATEGY, StrategyState.LIVE, actor="user:1", acknowledge_real_money=True
        )
    assert gate.asked == ["bybit"] and "risk disclosure" in refused.value.unmet[0]
    assert await state(sqlite_db) == "paper"

    async with sqlite_db.session(
        TENANT
    ) as s:  # no broker chosen: asked with a neutral venue name, still gated
        (await s.execute(select(m.Strategy))).scalar_one().config = {}
    with pytest.raises(PromotionRefused, match="not cleared"):
        await life.transition(
            TENANT, STRATEGY, StrategyState.LIVE, actor="user:1", acknowledge_real_money=True
        )
    assert gate.asked[-1] == "unknown"

    gate.reasons = []  # cleared: the next lock (paper evidence) is what refuses now
    with pytest.raises(PromotionRefused, match="not earned"):
        await life.transition(
            TENANT, STRATEGY, StrategyState.LIVE, actor="user:1", acknowledge_real_money=True
        )

    async with sqlite_db.session(
        TENANT
    ) as s:  # a paper broker moves no real money: the gate is not consulted
        (await s.execute(select(m.Strategy))).scalar_one().config = {"broker_key": "paper"}
    asked = len(gate.asked)
    with pytest.raises(PromotionRefused, match="not earned"):
        await life.transition(
            TENANT, STRATEGY, StrategyState.LIVE, actor="user:1", acknowledge_real_money=True
        )
    assert len(gate.asked) == asked
