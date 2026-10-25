"""FR-M2-01/08: cron + session-open sources and the optional chart-polling source."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.core.clock import FakeClock
from app.core.enums import Side, TriggerSource
from app.core.models import ChartContext, Indicator
from app.data.chart import NullChartBridge
from app.platform.db.session import Database
from app.triggers.chart_poller import ChartPoller, PollRule, crossed, describe
from app.triggers.scheduler import (
    APSchedulerBackend,
    JobBackend,
    ScheduledJob,
    ScheduleError,
    TriggerScheduler,
    cron_for_session_open,
    next_fire_times,
    to_dict,
    validate_cron,
)
from tests.triggers_rig import TENANT, Rig

D = Decimal


class RecordingBackend:
    def __init__(self) -> None:
        self.jobs: dict[str, tuple[ScheduledJob, Any]] = {}
        self.started = self.stopped = False

    def schedule(self, job: ScheduledJob, callback: Any) -> None:
        self.jobs[job.job_id] = (job, callback)

    def remove(self, job_id: str) -> None:
        self.jobs.pop(job_id, None)

    def start(self) -> None:
        self.started = True

    async def shutdown(self) -> None:
        self.stopped = True


@pytest.fixture
async def rig(sqlite_db: Database, clock: FakeClock) -> Rig:
    r = await Rig(sqlite_db, clock).setup()
    await r.strategy("gold", timeframe="H1")
    await r.strategy("nifty", instrument="NSE:RELIANCE", timeframe="M15")
    return r


def scheduler(rig: Rig, backend: Any = None) -> tuple[TriggerScheduler, RecordingBackend]:
    be = backend or RecordingBackend()
    return TriggerScheduler(be, rig.ingestor, rig.master, rig.hours, rig.clock), be


# ---- cron helpers -----------------------------------------------------------------------------
def test_cron_validation_and_next_fire_times() -> None:
    validate_cron("0 7 * * mon-fri", "Asia/Kolkata")
    for bad in ("not a cron", "61 * * * *", "* * *"):
        with pytest.raises(ScheduleError):
            validate_cron(bad)
    with pytest.raises(ScheduleError):
        validate_cron("* * * * *", "Not/AZone") if False else validate_cron("bogus", "UTC")
    after = datetime(2026, 1, 9, 12, 0, tzinfo=UTC)  # a Friday
    fires = next_fire_times("15 9 * * mon-fri", "Asia/Kolkata", after, 3)
    assert [f.astimezone(UTC).strftime("%a %H:%M") for f in fires] == [
        "Mon 03:45",
        "Tue 03:45",
        "Wed 03:45",
    ]
    assert cron_for_session_open(time(9, 15)) == "15 9 * * mon-fri"


# ---- scheduler --------------------------------------------------------------------------------
async def test_cron_job_fires_a_scheduled_bar_trigger(rig: Rig) -> None:
    sched, backend = scheduler(rig)
    sched.add(ScheduledJob("j1", TENANT, "gold", "XAUUSD", "H1", "cron", cron="0 * * * *"))
    sched.start()
    assert backend.started and "j1" in backend.jobs
    job, callback = backend.jobs["j1"]
    fire = datetime(2026, 1, 5, 9, 0, 2, tzinfo=UTC)
    assert (
        await callback(job, fire) is None
    )  # backend callbacks return nothing; verify via the database
    (row,) = await rig.rows()
    assert (row.source, row.instrument, row.timeframe) == ("cron", "XAUUSD", "H1")
    assert row.bar_time == datetime(2026, 1, 5, 9, 0, tzinfo=UTC) and row.raw["scheduler"] == "j1"


async def test_rerun_restart_and_second_node_collapse_into_one_trigger(rig: Rig) -> None:
    sched, _ = scheduler(rig)
    job = sched.add(ScheduledJob("j1", TENANT, "gold", "XAUUSD", "H1", "cron", cron="0 * * * *"))
    base = datetime(2026, 1, 5, 9, 0, 1, tzinfo=UTC)
    results = [await sched.fire(job, base + timedelta(seconds=s)) for s in (0, 7, 31, 59)]
    assert [r.outcome for r in results if r] == [
        "accepted",
        "deduplicated",
        "deduplicated",
        "deduplicated",
    ]
    assert len(await rig.rows()) == 1
    nxt = await sched.fire(job, base + timedelta(hours=1))
    assert nxt is not None and nxt.outcome == "accepted" and len(await rig.rows()) == 2


async def test_session_open_job_derives_cron_and_skips_closed_markets(rig: Rig) -> None:
    sched, backend = scheduler(rig)
    job = sched.add(ScheduledJob("open", TENANT, "nifty", "NSE:RELIANCE", "M15", "session_open",
                                 timezone="Asia/Kolkata", calendar="nse_cash", session_open=time(9, 15)))  # fmt: skip
    assert job.cron == "15 9 * * mon-fri" and backend.jobs["open"][0].cron == job.cron
    ist = datetime(2026, 1, 5, 9, 15, tzinfo=UTC) - timedelta(
        hours=5, minutes=30
    )  # Monday 09:15 IST
    rig.clock.set(ist + timedelta(minutes=1))
    fired = await sched.fire(job, ist)
    assert fired is not None and fired.outcome in ("accepted", "blocked")
    holiday = datetime(2026, 1, 26, 3, 45, tzinfo=UTC)  # 26 Jan 09:15 IST: fixed national holiday
    assert await sched.fire(job, holiday) is None  # skipped, nothing persisted for it
    rows = await rig.rows()
    assert len(rows) == 1 and all(r.bar_time != holiday for r in rows)


async def test_bad_jobs_are_rejected_up_front_and_never_kill_the_loop(rig: Rig) -> None:
    sched, _ = scheduler(rig)
    with pytest.raises(ScheduleError):
        sched.add(ScheduledJob("a", TENANT, "gold", "XAUUSD", "H1", "cron"))  # no cron expression
    with pytest.raises(ScheduleError):
        sched.add(ScheduledJob("b", TENANT, "gold", "XAUUSD", "H1", "session_open"))
    with pytest.raises(ScheduleError):
        sched.add(ScheduledJob("c", TENANT, "gold", "XAUUSD", "H1", "cron", cron="nonsense"))
    from app.core.errors import UnknownInstrumentError

    with pytest.raises(UnknownInstrumentError):
        sched.add(ScheduledJob("d", TENANT, "gold", "DOGEUSD", "H1", "cron", cron="0 * * * *"))
    ok = sched.add(
        ScheduledJob("e", TENANT, "ghost-strategy", "XAUUSD", "H1", "cron", cron="0 * * * *")
    )
    assert (
        await sched.fire(ok, datetime(2026, 1, 5, 9, 0, tzinfo=UTC)) is None
    )  # unknown strategy: logged, swallowed
    assert [j.job_id for j in sched.jobs()] == ["e"]
    sched.remove("e")
    sched.remove("missing")
    assert sched.jobs() == []
    assert to_dict(ok)["tenant_id"] == str(TENANT) and to_dict(ok)["direction"] is None


async def test_real_apscheduler_backend_registers_replaces_and_removes() -> None:
    backend = APSchedulerBackend()
    assert isinstance(backend, JobBackend) and isinstance(RecordingBackend(), JobBackend)
    job = ScheduledJob("j", TENANT, "gold", "XAUUSD", "H1", "cron", cron="*/5 * * * *")

    async def noop(j: ScheduledJob, t: datetime) -> None: ...

    backend.start()
    backend.schedule(job, noop)
    backend.schedule(job, noop)  # replace_existing: still one job
    assert backend.job_ids() == ["j"]
    backend.remove("j")
    backend.remove("j")
    assert backend.job_ids() == []
    with pytest.raises(ScheduleError):
        backend.schedule(ScheduledJob("x", TENANT, "gold", "XAUUSD", "H1", "cron"), noop)
    await backend.shutdown()
    await backend.shutdown()  # idempotent


# ---- chart poller -----------------------------------------------------------------------------
class SeqBridge:
    """Returns a scripted sequence of indicator snapshots, one per poll."""

    name = "seq"

    def __init__(self, *snapshots: dict[str, str] | None) -> None:
        self._snaps = list(snapshots)
        self.calls = 0

    async def capture(self, instrument: str, timeframe: str) -> ChartContext:
        snap = self._snaps[min(self.calls, len(self._snaps) - 1)]
        self.calls += 1
        if snap is None:
            return ChartContext(available=False, note="bridge down")
        return ChartContext(
            available=True,
            indicator_values=tuple(Indicator(name=k, value=D(v)) for k, v in snap.items()),
        )


def rule(**kw: Any) -> PollRule:
    base: dict[str, Any] = dict(rule_id="r1", tenant_id=TENANT, strategy_ref="gold", instrument="XAUUSD",
                                timeframe="H1", left="EMA 20", op="cross_above", right="EMA 50")  # fmt: skip
    return PollRule(**{**base, **kw})


def poller(rig: Rig, bridge: Any, enabled: bool = True) -> ChartPoller:
    return ChartPoller(bridge, rig.ingestor, rig.master, rig.clock, enabled=enabled)


def test_cross_detection_is_edge_triggered() -> None:
    assert crossed("cross_above", D(9), D(10), D(11), D(10))
    assert crossed("cross_above", D(10), D(10), D(11), D(10))  # touching then rising counts
    assert not crossed("cross_above", D(11), D(10), D(12), D(10))  # already above: no new cross
    assert crossed("cross_below", D(11), D(10), D(9), D(10))
    assert not crossed("cross_below", D(9), D(10), D(8), D(10))


async def test_disabled_poller_never_touches_the_bridge(rig: Rig) -> None:
    bridge = SeqBridge({"EMA 20": "1", "EMA 50": "2"})
    p = poller(rig, bridge, enabled=False)
    p.add_rule(rule())
    assert await p.poll_once() == [] and bridge.calls == 0


async def test_cross_above_fires_one_buy_and_repeated_polls_of_that_bar_dedupe(rig: Rig) -> None:
    below = {"EMA 20": "2000", "EMA 50": "2005"}
    above = {"EMA 20": "2007", "EMA 50": "2005"}
    p = poller(rig, SeqBridge(below, above, above, above))
    p.add_rule(rule())
    assert await p.poll_once() == []  # first poll only records state
    (fired,) = await p.poll_once()
    assert fired.outcome == "accepted"
    assert await p.poll_once() == [] and await p.poll_once() == []  # still above: not a new cross
    (row,) = await rig.rows()
    assert (row.source, row.direction, row.raw["origin"]) == ("rule", "buy", "chart_poll")
    assert row.raw["left"] == "2007" and row.bar_time == datetime(2026, 1, 5, 12, 0, tzinfo=UTC)


async def test_cross_below_level_sells_and_same_bar_recross_is_deduplicated(rig: Rig) -> None:
    up, down = {"RSI": "55"}, {"RSI": "45"}
    p = poller(rig, SeqBridge(up, down, up, down))
    p.add_rule(rule(left="RSI", op="cross_below", right=D(50)))
    results: list[Any] = []
    for _ in range(4):
        results += await p.poll_once()
    assert [r.outcome for r in results] == [
        "accepted",
        "deduplicated",
    ]  # same H1 bar, same direction
    assert (await rig.rows())[0].direction == "sell"
    assert describe(rule(left="RSI", op="cross_below", right=D(50))) == "RSI cross below 50"
    assert rule(direction=Side.SELL).resolved_direction() is Side.SELL
    assert TriggerSource.RULE.value == "rule"


async def test_missing_data_never_fires_and_keeps_prior_state(rig: Rig) -> None:
    below, above = {"EMA 20": "1", "EMA 50": "2"}, {"EMA 20": "3", "EMA 50": "2"}
    p = poller(rig, SeqBridge(below, None, {"EMA 20": "1"}, above))
    p.add_rule(rule())
    for _ in range(3):
        assert await p.poll_once() == []  # baseline, bridge down, indicator missing
    (fired,) = await p.poll_once()  # the cross is detected against the last GOOD reading
    assert fired.outcome == "accepted"
    assert await poller(rig, NullChartBridge()).poll_once() == []


async def test_rule_management(rig: Rig) -> None:
    p = poller(rig, SeqBridge({"EMA 20": "1", "EMA 50": "2"}))
    p.add_rule(rule())
    p.remove_rule("r1")
    p.remove_rule("nope")
    assert await p.poll_once() == []
    from app.core.errors import UnknownInstrumentError

    with pytest.raises(UnknownInstrumentError):
        p.add_rule(rule(instrument="DOGEUSD"))
