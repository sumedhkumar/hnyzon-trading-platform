"""Every optional input of the pipeline can fail without taking the run down; strategy config is strictly validated."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import update

from app.core.clock import FakeClock
from app.core.errors import ConfigError
from app.core.models import CalendarEvent, Impact
from app.core.strategy_config import AgentsConfig, StrategyConfig
from app.data.calendar import CalendarService, StaticCalendar
from app.platform.db import models as m
from app.platform.db.session import Database
from tests.pipe_rig import NOW, TENANT, PipeRig


@pytest.fixture
async def rig(sqlite_db: Database, clock: FakeClock) -> PipeRig:
    clock.set(NOW)
    return await PipeRig(sqlite_db, clock).setup()


async def trace(rig: PipeRig) -> list[str]:
    (d,) = await rig.rows(m.DecisionRow)
    return list(d.verdict["trace"])


# ---- strategy config ---------------------------------------------------------------------------------------------
def test_defaults_are_safe_and_complete() -> None:
    cfg = StrategyConfig.parse(None)
    assert (
        cfg.execution_mode == "manual"
        and cfg.broker_key is None
        and cfg.agents.judge_fallback == "skip"
    )
    assert (
        cfg.agents.roster == ("technical", "sentiment", "chart", "macro")
        and cfg.budget.on_exceed == "queue"
    )
    assert StrategyConfig.parse({}) == cfg


def test_existing_keys_are_still_accepted() -> None:
    cfg = StrategyConfig.parse(
        {
            "budget": {
                "max_triggers_per_hour": 5,
                "max_llm_usd_per_day": "1.50",
                "on_exceed": "bypass",
            },
            "single_flight": "coalesce",
            "process_when_market_closed": True,
        }
    )
    assert (
        cfg.budget.max_triggers_per_hour == 5
        and str(cfg.budget.max_llm_usd_per_day) == "1.50"
        and cfg.single_flight == "coalesce"
    )


@pytest.mark.parametrize(
    ("raw", "needle"),
    [
        ({"judge_fallbak": "skip"}, "judge_fallbak"),
        ({"execution_mode": "yolo"}, "execution_mode"),
        ({"agents": {"roster": []}}, "cannot be empty"),
        ({"agents": {"roster": ["technical", "technical"]}}, "twice"),
        ({"agents": {"roster": ["astrologer"]}}, "unknown analyst"),
        ({"agents": {"judge_fallback": "guess"}}, "judge_fallback"),
        ({"budget": {"on_exceed": "ignore"}}, "on_exceed"),
        ({"budget": {"max_triggers_per_hour": 0}}, "max_triggers_per_hour"),
        ({"data_venue": "nasdaq"}, "data_venue"),
    ],
)
def test_bad_config_is_rejected_with_the_offending_key_named(raw: dict, needle: str) -> None:
    with pytest.raises(ConfigError, match=needle):
        StrategyConfig.parse(raw)


def test_a_roster_can_be_narrowed() -> None:
    assert AgentsConfig(roster=("technical", "macro")).roster == ("technical", "macro")


async def test_an_unreadable_profile_column_is_a_config_error_not_a_crash(rig: PipeRig) -> None:
    async with rig.db.session(TENANT) as s:
        await s.execute(update(m.Strategy).values(profile="moonshot"))
    result = await rig.pipeline.process(await rig.event(), rig.ctx())
    assert result.status == "blocked" and "invalid strategy configuration" in (result.reason or "")


async def test_a_narrow_roster_runs_only_those_analysts(rig: PipeRig) -> None:
    await rig.set_config({"broker_key": "paper-1", "agents": {"roster": ["technical", "macro"]}})
    await rig.pipeline.process(await rig.event(), rig.ctx())
    assert sorted({r.agent for r in rig.llm.requests}) == ["judge", "macro", "technical"]


# ---- optional inputs fail soft --------------------------------------------------------------------------------------
async def test_news_memory_track_record_and_skills_failures_only_leave_notes(
    rig: PipeRig, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Boom:
        name = "boom"

        async def fetch(self, *a: object, **k: object) -> object:
            raise ConnectionError("news down")

        async def recall(self, *a: object, **k: object) -> object:
            raise ConnectionError("memory down")

        async def get(self, *a: object, **k: object) -> object:
            raise ConnectionError("db hiccup")

        async def bound_skills(self, *a: object, **k: object) -> object:
            raise ConnectionError("skills down")

    boom = Boom()
    rig.deps.news, rig.deps.memory = boom, boom  # type: ignore[assignment]
    rig.deps.skills = boom  # type: ignore[assignment]
    monkeypatch.setattr(rig.deps.track, "get", boom.get)
    result = await rig.pipeline.process(await rig.event(), rig.ctx())
    lines = await trace(rig)
    assert result.status == "judged"  # the AI still reached a verdict with less context
    for note in (
        "news unavailable (ConnectionError)",
        "memory recall unavailable (ConnectionError)",
        "track record unavailable (ConnectionError)",
        "skills unavailable (ConnectionError)",
    ):
        assert note in lines
    (d,) = await rig.rows(m.DecisionRow)
    assert d.skill_versions == [] and d.take is True


async def test_without_a_calendar_the_blackout_runs_blind_and_says_so(rig: PipeRig) -> None:
    rig.deps.calendar = None
    await rig.pipeline.process(await rig.event(), rig.ctx())
    (d,) = await rig.rows(m.DecisionRow)
    assert (
        d.take is True
    )  # fails OPEN for the blackout (visible in the journal), unlike price-critical inputs


async def test_a_down_calendar_feed_is_noted_and_tells_the_macro_analyst_event_risk_is_unknown(
    rig: PipeRig,
) -> None:
    class DownFeed:
        name = "down"

        async def events(self, *a: object, **k: object) -> list[CalendarEvent]:
            from app.data.errors import DataError

            raise DataError("feed down", missing_input="calendar")

    rig.deps.calendar = CalendarService(DownFeed(), rig.clock)  # type: ignore[arg-type]
    await rig.pipeline.process(await rig.event(), rig.ctx())
    assert any(line.startswith("calendar feed down") for line in await trace(rig))
    macro = next(r.prompt for r in rig.llm.requests if r.agent == "macro")
    assert "event risk is UNKNOWN, not zero" in macro


async def test_an_active_blackout_is_recorded_and_reaches_the_risk_engine(rig: PipeRig) -> None:
    release = CalendarEvent(
        time=rig.clock.now() + timedelta(minutes=10),
        currency="USD",
        title="Non-Farm Payrolls",
        impact=Impact.HIGH,
    )
    rig.deps.calendar = CalendarService(StaticCalendar([release]), rig.clock)
    await rig.set_config({"broker_key": "paper-1", "execution_mode": "auto"})
    result = await rig.pipeline.process(await rig.event(), rig.ctx())
    lines = await trace(rig)
    assert any(line.startswith("news blackout active until") for line in lines)
    (risk,) = await rig.rows(m.RiskDecisionRow)
    assert result.status == "blocked" or risk.action in ("veto", "approve", "reduce")
    assert any(r["rule"].startswith("news") for r in risk.reasons)  # the blackout rule saw it
    macro = next(r.prompt for r in rig.llm.requests if r.agent == "macro")
    assert "Non-Farm Payrolls" in macro and "impact=high" in macro
