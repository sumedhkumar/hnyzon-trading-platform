"""FR-M8-06: the weekly review (measure by code, PROPOSE by model) and its pure analysis helpers."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select

from app.core.clock import FakeClock, SequentialIdGenerator
from app.core.models.market import Candle
from app.llm.fake import FakeLLM
from app.memory.analytics import AnalyticsService
from app.memory.metrics import TradeRecord
from app.memory.review import (
    MIN_TRADES_FOR_PROPOSAL,
    WeeklyReviewService,
    exit_kind,
    off_session,
    overtrading,
    revenge_entries,
    week_of,
)
from app.platform.db import models as m
from app.platform.db.session import Database
from app.skills.proposals import SkillProposalService
from app.skills.repository import SkillRepository
from tests.memory_rig import STRATEGY, T0, TENANT, Seeder
from tests.test_skills import skill_text

D = Decimal
NOW = datetime(
    2026, 1, 14, 9, 0, tzinfo=UTC
)  # the Wednesday after the reviewed week (Mon 2026-01-05)


def tr(
    r: str,
    *,
    opened: datetime,
    hold: int = 30,
    instrument: str = "XAUUSD",
    session: str | None = "london",
    tid: str = "x",
) -> TradeRecord:
    return TradeRecord(trade_id=tid, strategy="gold", instrument=instrument, direction="buy", opened_at=opened, closed_at=opened + timedelta(minutes=hold),
                       r=D(r), pnl=D(r), fees=D(0), session=session, skill_versions=())  # fmt: skip


class PriceHistory:
    """Market data stub: flat candles every 15 minutes, with one spike that reaches 2025."""

    name = "stub"
    execution_grade = False

    def __init__(self, spike_at: datetime) -> None:
        self.spike_at = spike_at

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> list[Candle]:
        out, t = [], T0
        while t < T0 + timedelta(days=7):
            high = D(2025) if t == self.spike_at else D(2005)
            out.append(Candle(time=t, open=D(2000), high=high, low=D(1995), close=D(2001)))
            t += timedelta(minutes=15)
        return out


# ---- pure analysis ---------------------------------------------------------------------------------------------------
def test_week_of_is_the_monday() -> None:
    assert week_of(datetime(2026, 1, 11, 23, 0, tzinfo=UTC)) == datetime(2026, 1, 5, tzinfo=UTC)
    assert week_of(T0) == datetime(2026, 1, 5, tzinfo=UTC)


def test_exit_kind_prefers_the_recorded_reason_then_the_price() -> None:
    assert exit_kind(None, None, None, "tp") == "tp" and exit_kind(D(1), D(2), D(3), "sl") == "sl"
    assert (
        exit_kind(D("2019.9"), D(1990), D(2020), None) == "tp"
        and exit_kind(D("1990.1"), D(1990), D(2020), None) == "sl"
    )
    assert (
        exit_kind(D(2005), D(1990), D(2020), "manual") == "other"
        and exit_kind(None, D(1), D(2), None) == "other"
    )
    assert exit_kind(D(5), None, D(0), None) == "other"


def test_overtrading_needs_a_typical_day_to_compare_against() -> None:
    day = datetime(2026, 1, 5, 8, tzinfo=UTC)
    assert (
        overtrading([tr("1", opened=day + timedelta(minutes=i)) for i in range(20)]) is None
    )  # a single day: nothing to compare
    spread = [
        tr("1", opened=day + timedelta(days=d, minutes=i), tid=f"{d}-{i}")
        for d in range(4)
        for i in range(2)
    ]
    busy = [tr("1", opened=day + timedelta(days=4, minutes=i), tid=f"b-{i}") for i in range(9)]
    found = overtrading(spread + busy)
    assert (
        found is not None
        and found.kind == "overtrading"
        and len(found.trade_ids) == 9
        and "1 day(s)" in found.detail
    )
    assert overtrading(spread) is None


def test_revenge_entries_look_at_the_same_instrument_within_fifteen_minutes() -> None:
    t = datetime(2026, 1, 5, 8, tzinfo=UTC)
    loss = tr("-1", opened=t, hold=10, tid="loss")
    quick = tr(
        "1", opened=t + timedelta(minutes=20), tid="quick"
    )  # opens 10 min after the loss closed
    late = tr("1", opened=t + timedelta(hours=2), tid="late")
    other = tr("1", opened=t + timedelta(minutes=20), instrument="EURUSD", tid="other")
    found = revenge_entries([loss, quick, late, other])
    assert found is not None and found.trade_ids == ["quick"] and "1 entry" in found.detail
    assert (
        revenge_entries([loss, late]) is None
        and revenge_entries([tr("1", opened=t), quick]) is None
    )


def test_off_session_only_applies_when_sessions_are_configured() -> None:
    t = datetime(2026, 1, 5, 8, tzinfo=UTC)
    trades = [
        tr("1", opened=t, session="asia", tid="a"),
        tr("1", opened=t, session="london", tid="b"),
        tr("1", opened=t, session=None, tid="c"),
    ]
    assert off_session(trades, ()) is None
    found = off_session(trades, ("london",))
    assert found is not None and found.trade_ids == ["a"]
    assert off_session([trades[1]], ("london",)) is None


# ---- the review service -------------------------------------------------------------------------------------------------
async def journal(seeder: Seeder) -> None:
    """24 trades in the week of 2026-01-05: Tuesday is a binge of quick re-entries, every other one a loss."""
    for day in (0, 2, 3, 4):  # 12 ordinary trades, 3 per day
        for i, r in enumerate(("2", "1", "2")):
            await seeder.trade(r=r, close_reason="tp", at=T0 + timedelta(days=day, hours=4 * i))
    for i in range(12):
        lost = i % 2 == 0
        await seeder.trade(
            r="-1" if lost else "2",
            close_reason="sl" if lost else "tp",
            hold_minutes=5,
            at=T0 + timedelta(days=1, minutes=20 * i),
        )


@pytest.fixture
async def rig(
    sqlite_db: Database, clock: FakeClock
) -> tuple[Seeder, SkillRepository, SkillProposalService]:
    clock.set(NOW)
    seeder = Seeder(sqlite_db)
    await seeder.base()
    repo = SkillRepository(sqlite_db, clock, SequentialIdGenerator(51_000))
    await repo.create(TENANT, skill_text(), author="u")
    await repo.bind(TENANT, STRATEGY, "demo-skill")
    return seeder, repo, SkillProposalService(sqlite_db, repo, clock, SequentialIdGenerator(52_000))


def service(
    db: Database,
    clock: FakeClock,
    rig: tuple[Seeder, SkillRepository, SkillProposalService],
    **kw: Any,
) -> WeeklyReviewService:
    return WeeklyReviewService(
        db, clock, SequentialIdGenerator(53_000), AnalyticsService(db), rig[1], rig[2], **kw
    )


async def test_the_review_measures_the_week_and_stores_it(
    rig: Any, sqlite_db: Database, clock: FakeClock
) -> None:
    await journal(rig[0])
    await rig[0].trade(
        r="-1",
        close_reason="sl",
        at=T0 + timedelta(days=2, hours=20),
        hold_minutes=30,
        session="asia",
    )
    spike = T0 + timedelta(days=2, hours=20, minutes=45)  # 15 minutes after that stop-out closed
    svc = service(
        sqlite_db, clock, rig, provider=PriceHistory(spike), allowed_sessions=("london", "new_york")
    )
    report = await svc.run(TENANT, STRATEGY)
    kinds = {f.kind for f in report.findings}
    assert {"overtrading", "revenge_trading", "off_session", "sl_hunting"} <= kinds
    assert (
        report.week_start == datetime(2026, 1, 5, tzinfo=UTC)
        and report.metrics["trades"] == 25
        and report.proposal_id is None
    )
    ta = report.target_achievement
    assert (ta["tp"], ta["sl"], ta["sample"], ta["ratio"]) == (18, 7, 25, "0.7200")
    hunting = report.sl_hunting
    assert (hunting["stopped"], hunting["hunted"], hunting["rate"]) == (7, 1, "0.1429")
    async with sqlite_db.session(TENANT) as s:
        stored = (await s.execute(select(m.WeeklyReviewRow))).scalars().all()
    assert (
        len(stored) == 1
        and stored[0].report["findings"]
        and stored[0].week_start == report.week_start
    )
    again = await svc.run(TENANT, STRATEGY)  # the same week is served from the stored row...
    assert again.as_dict()["findings"] == report.as_dict()["findings"]
    await svc.run(
        TENANT, STRATEGY, force=True
    )  # ...unless forced, and then the row is updated in place
    async with sqlite_db.session(TENANT) as s:
        assert len((await s.execute(select(m.WeeklyReviewRow))).scalars().all()) == 1


async def test_an_empty_or_thin_week_says_so_and_never_proposes(
    rig: Any, sqlite_db: Database, clock: FakeClock
) -> None:
    llm = FakeLLM({"review": "{}"})
    svc = service(sqlite_db, clock, rig, llm=llm)
    empty = await svc.run(TENANT, STRATEGY)
    assert (
        empty.notes[0] == "no closed trades this week: nothing to review"
        and empty.proposal_id is None
    )
    assert empty.sl_hunting["note"] == "no stop-outs this week"
    await rig[0].trade(r="-1", close_reason="sl", at=T0 + timedelta(hours=1))
    thin = await svc.run(TENANT, STRATEGY, force=True)
    assert (
        f"1 trades is below the {MIN_TRADES_FOR_PROPOSAL}" in thin.notes[-1] and llm.requests == []
    )
    assert (
        thin.sl_hunting["note"] == "no price history source configured"
        and thin.sl_hunting["stopped"] == 1
    )


async def test_the_model_drafts_a_proposal_that_is_never_applied(
    rig: Any, sqlite_db: Database, clock: FakeClock
) -> None:
    """Module 6 DoD: weekly review on a fixture journal -> report + proposed diff, nothing auto-applied."""
    seeder, repo, proposals = rig
    await journal(seeder)
    base = (await repo.get(TENANT, "demo-skill")).doc.content
    draft = base.replace(
        "- Spread is wide relative",
        "- Three entries inside one hour: stand aside.\n- Spread is wide relative",
    )
    llm = FakeLLM(
        {
            "review": json.dumps(
                {
                    "skill_slug": "demo-skill",
                    "summary": "stop re-entering straight after a loss",
                    "new_text": draft,
                }
            )
        }
    )
    report = await service(sqlite_db, clock, rig, llm=llm).run(TENANT, STRATEGY)
    assert (
        report.proposal_id is not None
        and len(llm.requests) == 1
        and "MEASURED REPORT" in llm.requests[0].prompt
    )
    (pending,) = await proposals.pending(TENANT)
    assert (
        pending.id == report.proposal_id
        and pending.proposed_by == "agent:weekly-review"
        and pending.status == "proposed"
    )
    assert pending.evidence_trade_ids and "Three entries" in pending.diff
    assert (
        await repo.get(TENANT, "demo-skill")
    ).ref.version == "1.0.0"  # the active skill did not move


@pytest.mark.parametrize(
    ("answer", "note"),
    [
        (
            '{"skill_slug": "other-skill", "summary": "xyz", "new_text": "' + "y" * 60 + '"}',
            "targeted 'other-skill'",
        ),
        ("not json at all", "no proposal produced"),
        (
            '{"skill_slug": "demo-skill", "summary": "xyz", "new_text": "' + "z" * 60 + '"}',
            "refused",
        ),
    ],
)
async def test_a_bad_draft_is_discarded_with_a_note(
    rig: Any, sqlite_db: Database, clock: FakeClock, answer: str, note: str
) -> None:
    await journal(rig[0])
    report = await service(sqlite_db, clock, rig, llm=FakeLLM({"review": answer})).run(
        TENANT, STRATEGY
    )
    assert report.proposal_id is None and any(note in n for n in report.notes), report.notes
    assert await rig[2].pending(TENANT) == []


async def test_no_bound_strategy_skill_means_nothing_to_propose(
    rig: Any, sqlite_db: Database, clock: FakeClock
) -> None:
    await journal(rig[0])
    await rig[1].unbind(TENANT, STRATEGY, "demo-skill")
    report = await service(sqlite_db, clock, rig, llm=FakeLLM({"review": "{}"})).run(
        TENANT, STRATEGY
    )
    assert report.proposal_id is None and "no strategy skill is bound" in report.notes[-1]


async def test_review_skills_from_the_library_feed_the_prompt(
    rig: Any, sqlite_db: Database, clock: FakeClock
) -> None:
    await journal(rig[0])
    await rig[1].seed_library(TENANT)
    llm = FakeLLM({"review": "{}"})
    await service(sqlite_db, clock, rig, llm=llm).run(TENANT, STRATEGY)
    prompt = llm.requests[0].prompt
    assert "REVIEW METHOD" in prompt and "(review skills are not installed)" not in prompt
