"""FR-M12-04/05/06/07: supervisor states, scheduled jobs, event hub, operational metrics, backup + restore drill."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import uuid
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from prometheus_client import CollectorRegistry, generate_latest

from app.api.hub import EventHub
from app.core.clock import FakeClock, SequentialIdGenerator
from app.execution.killswitch_store import KillSwitchStore
from app.llm.accounting import UsageStore
from app.platform import backup as bk
from app.platform.db.session import Database
from app.platform.jobs import JobScheduler, JobSpec, next_due
from app.platform.kv import InMemoryKV
from app.platform.ops_metrics import OpsMetrics
from app.platform.supervisor import ServiceState, ServiceStatus, Supervisor
from tests.dbutil import migrate_up
from tests.memory_rig import STRATEGY, T0, TENANT, Seeder

D = Decimal


# ---- supervisor -------------------------------------------------------------------------------------------------------------
class Timeline:
    """Lets tests run supervisors without real waiting: sleeping advances the fake clock."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock, self.slept = clock, []  # type: ignore[var-annotated]

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.clock.advance(seconds=seconds)
        await asyncio.sleep(0)


async def settle(predicate: Any, *, tries: int = 400) -> None:
    for _ in range(tries):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never became true")


async def test_a_healthy_service_is_running_and_stops_cleanly(clock: FakeClock) -> None:
    seen: list[ServiceStatus] = []

    async def on_change(status: ServiceStatus) -> None:
        seen.append(status)

    async def forever(stop: asyncio.Event) -> None:
        await stop.wait()

    sup = Supervisor(clock, on_change=on_change)
    sup.add("dispatcher", forever, critical=True)
    assert sup.get("dispatcher").state is ServiceState.STOPPED
    await sup.start()
    await settle(lambda: sup.all_healthy)
    assert sup.status()[0].critical and sup.get("dispatcher").describe() == "dispatcher: running"
    await sup.stop()
    assert sup.get("dispatcher").state is ServiceState.STOPPED
    assert [s.state for s in seen] == [
        ServiceState.STARTING,
        ServiceState.RUNNING,
        ServiceState.STOPPED,
    ]
    with pytest.raises(ValueError, match="already registered"):
        sup.add("dispatcher", forever)


async def test_a_crashing_service_restarts_with_a_growing_cooldown_and_shows_its_state(
    clock: FakeClock,
) -> None:
    clock.set(T0)
    timeline = Timeline(clock)
    attempts = {"n": 0}
    states: list[ServiceState] = []

    async def flaky(stop: asyncio.Event) -> None:
        attempts["n"] += 1
        if attempts["n"] <= 3:
            raise RuntimeError("password=hunter2 leaked in a message")
        await stop.wait()

    async def on_change(status: ServiceStatus) -> None:
        states.append(status.state)
        if status.state is ServiceState.RESTARTING:
            assert (
                status.next_attempt_at is not None
                and status.last_error == "RuntimeError"
                and "hunter2" not in status.describe()
            )

    sup = Supervisor(
        clock, on_change=on_change, sleep=timeline.sleep, base_cooldown=2, max_cooldown=60
    )
    sup.add("poller", flaky)
    await sup.start()
    await settle(lambda: sup.get("poller").state is ServiceState.RUNNING and attempts["n"] == 4)
    assert timeline.slept == [2.0, 4.0, 8.0]  # exponential cooldown, never a hot loop
    assert sup.get("poller").restarts == 3
    assert ServiceState.RESTARTING in states
    await sup.stop()


async def test_a_service_that_keeps_crashing_ends_in_a_named_failed_state(clock: FakeClock) -> None:
    timeline = Timeline(clock)

    async def broken(stop: asyncio.Event) -> None:
        raise ValueError("nope")

    async def quits(stop: asyncio.Event) -> None:
        return None  # returning without being asked to stop is also a failure

    sup = Supervisor(clock, sleep=timeline.sleep, max_restarts=2, base_cooldown=1)
    sup.add("broken", broken, critical=True)
    sup.add("quitter", quits)
    await sup.start()
    await settle(
        lambda: (
            sup.get("broken").state is ServiceState.FAILED
            and sup.get("quitter").state is ServiceState.FAILED
        )
    )
    failed = sup.get("broken")
    assert (
        "FAILED" in failed.describe()
        and "needs attention" in failed.describe()
        and failed.last_error == "ValueError"
    )
    assert sup.get("quitter").last_error == "exited unexpectedly" and not sup.all_healthy
    await sup.stop()


async def test_a_long_healthy_run_earns_the_crash_budget_back(clock: FakeClock) -> None:
    timeline = Timeline(clock)
    runs = {"n": 0}

    async def stable_then_crash(stop: asyncio.Event) -> None:
        runs["n"] += 1
        if runs["n"] <= 6:
            clock.advance(seconds=300)  # it ran for 5 minutes before crashing: not a crash loop
            raise RuntimeError("blip")
        await stop.wait()

    sup = Supervisor(
        clock, sleep=timeline.sleep, max_restarts=2, healthy_after=120, base_cooldown=1
    )
    sup.add("long-runner", stable_then_crash)
    await sup.start()
    await settle(lambda: runs["n"] == 7 and sup.get("long-runner").state is ServiceState.RUNNING)
    assert max(timeline.slept) == 1.0  # the cooldown never grew: each crash was a fresh incident
    await sup.stop()


async def test_a_broken_state_callback_cannot_break_supervision(clock: FakeClock) -> None:
    async def bad(status: ServiceStatus) -> None:
        raise RuntimeError("callback bug")

    async def forever(stop: asyncio.Event) -> None:
        await stop.wait()

    sup = Supervisor(clock, on_change=bad)
    sup.add("svc", forever)
    await sup.start()
    await settle(lambda: sup.all_healthy)
    await sup.stop()


# ---- scheduled jobs -----------------------------------------------------------------------------------------------------------
def test_schedules_are_validated_and_next_due_is_computed() -> None:
    async def noop(tenant: uuid.UUID) -> str:
        return "ok"

    for kwargs in (
        {},
        {"every": timedelta(hours=1), "daily_at": time(1)},
        {"every": timedelta(hours=1), "weekday": 1},
        {"daily_at": time(1), "weekday": 9},
    ):
        with pytest.raises(ValueError):
            JobSpec("bad", noop, **kwargs)
    now = datetime(2026, 1, 7, 12, 0, tzinfo=UTC)  # a Wednesday
    every = JobSpec("e", noop, every=timedelta(minutes=5))
    assert next_due(every, None, now) == now and next_due(every, now, now) == now + timedelta(
        minutes=5
    )
    daily = JobSpec("d", noop, daily_at=time(2, 0))
    assert next_due(daily, now, now) == datetime(2026, 1, 8, 2, 0, tzinfo=UTC)
    assert next_due(daily, datetime(2026, 1, 7, 1, 0, tzinfo=UTC), now) == datetime(
        2026, 1, 7, 2, 0, tzinfo=UTC
    )
    monday = JobSpec("w", noop, daily_at=time(7, 0), weekday=0)
    assert next_due(monday, now, now) == datetime(2026, 1, 12, 7, 0, tzinfo=UTC)


@pytest.fixture
async def jobs_env(sqlite_db: Database, clock: FakeClock) -> tuple[Database, FakeClock]:
    clock.set(T0)
    await Seeder(sqlite_db).base()
    return sqlite_db, clock


async def test_jobs_run_when_due_are_recorded_and_not_repeated_early(
    jobs_env: tuple[Database, FakeClock],
) -> None:
    db, clock = jobs_env
    calls: list[uuid.UUID] = []

    async def sync(tenant: uuid.UUID) -> str:
        calls.append(tenant)
        return "synced 3"

    sched = JobScheduler(
        db,
        clock,
        SequentialIdGenerator(90_000),
        InMemoryKV(clock),
        [JobSpec("sync", sync, every=timedelta(minutes=5), description="d")],
    )
    first = await sched.tick([TENANT])
    assert [(r.job, r.status, r.detail) for r in first] == [("sync", "ok", "synced 3")]
    assert await sched.tick([TENANT]) == [] and len(calls) == 1  # not due again yet
    status = (await sched.status(TENANT))[0]
    assert (status.last_status, status.last_detail, status.next_due) == (
        "ok",
        "synced 3",
        T0 + timedelta(minutes=5),
    )
    clock.advance(minutes=5)
    assert len(await sched.tick([TENANT])) == 1 and len(calls) == 2
    assert sched.names == ["sync"]


async def test_failures_timeouts_and_leases(jobs_env: tuple[Database, FakeClock]) -> None:
    db, clock = jobs_env
    failures: list[tuple[str, str]] = []

    async def on_failure(tenant: uuid.UUID, job: str, detail: str) -> None:
        failures.append((job, detail))

    async def explode(tenant: uuid.UUID) -> str:
        raise RuntimeError("venue said no")

    async def slow(tenant: uuid.UUID) -> str:
        await asyncio.sleep(5)
        return "never"

    kv = InMemoryKV(clock)
    sched = JobScheduler(
        db, clock, SequentialIdGenerator(91_000), kv, [JobSpec("boom", explode, every=timedelta(hours=1)), JobSpec("slow", slow, every=timedelta(hours=1), timeout=0.05)], on_failure=on_failure
    )  # fmt: skip
    results = {r.job: r for r in await sched.tick([TENANT])}
    assert results["boom"].status == "failed" and "RuntimeError" in results["boom"].detail
    assert results["slow"].status == "failed" and "timed out" in results["slow"].detail
    assert [f[0] for f in failures] == ["boom", "slow"]
    assert (
        await sched.tick([TENANT]) == []
    )  # a failed job waits for its NEXT slot: no hot retry loop
    # another process holds the lease => this one does not run the job
    assert await kv.set_if_absent(f"job:{TENANT}:boom", "other", ttl=60)
    assert await sched.run_now(TENANT, "boom") is None
    await kv.delete(f"job:{TENANT}:boom")
    manual = await sched.run_now(TENANT, "boom")
    assert manual is not None and manual.status == "failed"
    with pytest.raises(ValueError, match="unique"):
        JobScheduler(
            db,
            clock,
            SequentialIdGenerator(1),
            kv,
            [
                JobSpec("a", explode, every=timedelta(hours=1)),
                JobSpec("a", explode, every=timedelta(hours=1)),
            ],
        )


async def test_a_failing_failure_callback_and_a_broken_tenant_list_do_not_stop_the_loop(
    jobs_env: tuple[Database, FakeClock],
) -> None:
    db, clock = jobs_env

    async def explode(tenant: uuid.UUID) -> str:
        raise RuntimeError("x")

    async def bad_callback(tenant: uuid.UUID, job: str, detail: str) -> None:
        raise RuntimeError("notification down")

    sched = JobScheduler(
        db,
        clock,
        SequentialIdGenerator(92_000),
        InMemoryKV(clock),
        [JobSpec("boom", explode, every=timedelta(hours=1))],
        on_failure=bad_callback,
    )
    assert (await sched.tick([TENANT]))[0].status == "failed"
    stop, calls = asyncio.Event(), {"n": 0}

    async def tenants() -> list[uuid.UUID]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("tenant list failed")
        stop.set()
        return [TENANT]

    await asyncio.wait_for(sched.loop(stop, tenants, interval=0.01), timeout=5)
    assert calls["n"] == 2


# ---- event hub ----------------------------------------------------------------------------------------------------------------------
async def test_the_hub_delivers_per_tenant_replays_a_backlog_and_never_blocks_the_publisher() -> (
    None
):
    hub = EventHub()
    other = uuid.UUID(int=999)
    hub.publish(TENANT, "progress", {"n": 1})
    hub.publish(other, "progress", {"n": 99})
    stream = hub.subscribe(TENANT)
    first = await stream.__anext__()
    assert first[0] == "progress" and first[1] == {
        "n": 1
    }  # the backlog: what happened a moment before the page opened
    assert hub.subscribers == 1
    hub.publish(TENANT, "decision", {"n": 2})
    hub.publish(other, "decision", {"n": 98})
    second = await stream.__anext__()
    assert second[:2] == ("decision", {"n": 2}) and int(second[2]) > int(first[2])
    await stream.aclose()
    assert hub.subscribers == 0
    only = hub.subscribe(TENANT, kinds=frozenset({"order"}), backlog=False)
    waiter = asyncio.ensure_future(only.__anext__())
    await asyncio.sleep(0)
    hub.publish(TENANT, "progress", {"ignored": True})
    hub.publish(TENANT, "order", {"n": 3})
    assert (await asyncio.wait_for(waiter, 2))[:2] == ("order", {"n": 3})
    await only.aclose()
    assert [e.kind for e in hub.recent(TENANT)] == ["progress", "decision", "progress", "order"]
    assert [e.kind for e in hub.recent(TENANT, kinds=frozenset({"order"}))] == ["order"]


async def test_a_slow_subscriber_loses_old_events_instead_of_slowing_the_publisher() -> None:
    hub = EventHub()
    stream = hub.subscribe(TENANT, backlog=False)
    waiter = asyncio.ensure_future(stream.__anext__())
    await asyncio.sleep(0)
    for n in range(500):  # far more than the queue holds, with nobody reading
        hub.publish(TENANT, "progress", {"n": n})
    first = await asyncio.wait_for(waiter, 2)
    assert first[1]["n"] >= 0
    rest = [await asyncio.wait_for(stream.__anext__(), 2) for _ in range(99)]
    assert rest[-1][1]["n"] == 499  # the newest events survived
    await stream.aclose()
    resumed = [e.id async for e in _take(hub.subscribe(TENANT, after=498), 1)]
    assert resumed and resumed[0] > 498  # Last-Event-ID style resume


async def _take(source: Any, n: int) -> Any:
    count = 0
    async for item in source:
        yield _Id(int(item[2]))
        count += 1
        if count >= n:
            break


class _Id:
    def __init__(self, id: int) -> None:
        self.id = id


# ---- operational metrics ----------------------------------------------------------------------------------------------------------
async def test_scrape_time_gauges_come_from_the_database(
    sqlite_db: Database, clock: FakeClock
) -> None:
    clock.set(T0 + timedelta(days=1))
    seeder = Seeder(sqlite_db)
    await seeder.base()
    await seeder.trade(r="2", at=T0 + timedelta(hours=1))
    await seeder.trade(
        r="-1", at=T0 + timedelta(hours=3), evidence=False
    )  # an incomplete reason chain
    async with sqlite_db.session(TENANT) as s:
        s.add(m_snapshot(clock))
    registry = CollectorRegistry()
    ops = OpsMetrics(registry)
    ks = KillSwitchStore(sqlite_db, clock, SequentialIdGenerator(93_000))
    await ks.engage(TENANT, reason="drill", actor="user:1")
    await ops.refresh(
        sqlite_db,
        clock,
        [TENANT],
        usage=UsageStore(sqlite_db, clock, SequentialIdGenerator(94_000)),
        kill_switch=ks,
    )
    text = generate_latest(registry).decode()
    assert "hnyzon_journal_complete_ratio 0.5" in text and "hnyzon_kill_switch_engaged 1.0" in text
    assert (
        'hnyzon_calibration_ece{strategy="gold"} 0.07' in text
        and 'hnyzon_open_positions{environment="PAPER"} 0.0' in text
    )
    assert "hnyzon_llm_spend_usd_today 0.0" in text
    ops.record_service(ServiceStatus("jobs", ServiceState.RESTARTING, clock.now()))
    ops.record_reconciliation(True, 1234.0)
    ops.record_reconciliation(False, 9999.0)
    text = generate_latest(registry).decode()
    assert (
        'hnyzon_service_state{name="jobs",state="restarting"} 1.0' in text
        and 'hnyzon_service_state{name="jobs",state="running"} 0.0' in text
    )
    assert (
        "hnyzon_reconciliation_clean 0.0" in text
        and "hnyzon_reconciliation_last_clean_timestamp_seconds 1234.0" in text
    )
    await ops.refresh(
        sqlite_db, clock, [uuid.UUID(int=12345)]
    )  # an unknown tenant: logged, never raised


def m_snapshot(clock: FakeClock) -> Any:
    from app.platform.db import models as m

    return m.CalibrationSnapshotRow(
        id=uuid.UUID(int=95_000),
        tenant_id=TENANT,
        strategy_id=STRATEGY,
        status="calibrated",
        samples=60,
        ece=D("0.07"),
        buckets=[],
        config={},
        computed_at=clock.now(),
    )


# ---- backup, restore, drill (FR-M12-07) --------------------------------------------------------------------------------------------------
@pytest.fixture
async def live_db(tmp_path: Path, clock: FakeClock) -> tuple[str, Database]:
    clock.set(T0)
    url = f"sqlite+aiosqlite:///{(tmp_path / 'live.sqlite3').as_posix()}"
    await migrate_up(url)
    db = Database(url)
    seeder = Seeder(db)
    await seeder.base()
    await seeder.trade(r="2")
    await seeder.trade(r="-1", at=T0 + timedelta(hours=2))
    async with db.session(TENANT) as s:  # an audit chain to verify
        from app.platform import audit

        await audit.AuditLog(s, clock, SequentialIdGenerator(96_000)).record(
            actor="user:1", action="test", target="x"
        )
    return url, db


async def test_backup_verify_and_restore_round_trip(
    live_db: tuple[str, Database], tmp_path: Path, clock: FakeClock
) -> None:
    url, db = live_db
    info = await bk.backup(url, tmp_path / "out", clock)
    assert (
        info.path.exists()
        and info.manifest_path.exists()
        and info.kind == "sqlite"
        and info.schema_revision
        and "password" not in info.source.lower()
    )
    assert bk.verify(info.path).sha256 == info.sha256
    restored = bk.restore_sqlite(info.path, tmp_path / "restored" / "db.sqlite3")
    with contextlib.closing(sqlite3.connect(restored)) as conn:
        assert conn.execute("select count(*) from decision").fetchone() == (2,)
    with pytest.raises(bk.BackupError, match="already exists"):
        bk.restore_sqlite(info.path, restored)
    bk.restore_sqlite(info.path, restored, overwrite=True)
    await db.dispose()


async def test_tampering_missing_files_and_wrong_keys_are_detected(
    live_db: tuple[str, Database], tmp_path: Path, clock: FakeClock
) -> None:
    url, db = live_db
    key = Fernet.generate_key().decode()
    info = await bk.backup(url, tmp_path / "enc", clock, encrypt_key=key)
    assert (
        info.encrypted
        and info.path.name.endswith(".enc")
        and b"SQLite format" not in info.path.read_bytes()[:20]
    )
    with pytest.raises(bk.BackupError, match="encrypted"):
        bk.restore_sqlite(info.path, tmp_path / "a.sqlite3")
    with pytest.raises(bk.BackupError, match="wrong key"):
        bk.restore_sqlite(
            info.path, tmp_path / "b.sqlite3", decrypt_key=Fernet.generate_key().decode()
        )
    ok = bk.restore_sqlite(info.path, tmp_path / "c.sqlite3", decrypt_key=key)
    assert ok.exists()
    plain = await bk.backup(url, tmp_path / "plain", clock)
    data = bytearray(plain.path.read_bytes())
    data[200] ^= 0xFF
    plain.path.write_bytes(bytes(data))
    with pytest.raises(bk.BackupError, match="does not match its manifest"):
        bk.verify(plain.path)
    plain.manifest_path.unlink()
    with pytest.raises(bk.BackupError, match="no manifest"):
        bk.verify(plain.path)
    with pytest.raises(bk.BackupError, match="in-memory"):
        bk.sqlite_path("sqlite+aiosqlite:///:memory:")
    with pytest.raises(bk.BackupError, match="unsupported"):
        await bk.backup("mysql://x/y", tmp_path / "x", clock)
    with pytest.raises(bk.BackupError, match="does not exist"):
        await bk.backup(
            f"sqlite+aiosqlite:///{(tmp_path / 'nope.sqlite3').as_posix()}", tmp_path / "x", clock
        )
    await db.dispose()


async def test_the_restore_drill_compares_every_table_and_verifies_the_audit_chain(
    live_db: tuple[str, Database], tmp_path: Path, clock: FakeClock
) -> None:
    url, db = live_db
    report = await bk.drill(url, tmp_path / "drill", clock)
    assert (
        report.ok
        and report.problems == []
        and report.tables["decision"] == (2, 2)
        and list(report.audit_chains.values()) == [True]
    )
    assert all(before == after for before, after in report.tables.values())
    encrypted = await bk.drill(
        url, tmp_path / "drill2", clock, encrypt_key=Fernet.generate_key().decode()
    )
    assert encrypted.ok
    with pytest.raises(bk.BackupError, match="SQLite"):
        await bk.drill("postgresql+asyncpg://u@h/db", tmp_path, clock)
    await db.dispose()


async def test_old_backups_are_pruned_newest_kept(
    live_db: tuple[str, Database], tmp_path: Path, clock: FakeClock
) -> None:
    url, db = live_db
    for _ in range(4):
        await bk.backup(url, tmp_path / "keep", clock)
        clock.advance(hours=1)
    removed = bk.prune(tmp_path / "keep", 2)
    kept = sorted(
        p.name for p in (tmp_path / "keep").iterdir() if not p.name.endswith(".manifest.json")
    )
    assert (
        len(removed) == 2
        and len(kept) == 2
        and len(list((tmp_path / "keep").glob("*.manifest.json"))) == 2
    )
    await db.dispose()


def test_the_postgres_tools_are_required_and_reported_plainly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("shutil.which", lambda name: None)
    with pytest.raises(bk.BackupError, match="PostgreSQL client tools"):
        bk._find("pg_dump")
    env = bk._pg_env("postgresql+asyncpg://bob:s3cr3t@db.example:6543/trading")
    assert (env["PGHOST"], env["PGPORT"], env["PGUSER"], env["PGPASSWORD"], env["PGDATABASE"]) == (
        "db.example",
        "6543",
        "bob",
        "s3cr3t",
        "trading",
    )
    assert "s3cr3t" not in bk.safe_source("postgresql+asyncpg://bob:s3cr3t@db.example:6543/trading")


# ---- Postgres path (needs the PostgreSQL client tools: PATH, or TEST_PG_BIN pointing at their folder) ------------------------------------
@pytest.mark.postgres
async def test_a_postgres_backup_restores_into_a_fresh_database(
    pg: Any, tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import shutil

    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine

    bin_dir = os.environ.get("TEST_PG_BIN")
    if bin_dir:
        monkeypatch.setenv("PATH", bin_dir + os.pathsep + os.environ["PATH"])
    if shutil.which("pg_dump") is None or shutil.which("pg_restore") is None:
        pytest.skip("PostgreSQL client tools not found (set TEST_PG_BIN)")
    seeder = Seeder(pg.owner)
    await seeder.base()
    await seeder.trade(r="2")
    info = await bk.backup(pg.owner_url, tmp_path, clock, pg_revision="0008")
    assert (
        info.kind == "postgres" and info.schema_revision == "0008" and bk.verify(info.path).size > 0
    )
    target = make_url(pg.owner_url).set(database="hnyzon_restore_drill")
    admin = create_async_engine(pg.owner_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text("DROP DATABASE IF EXISTS hnyzon_restore_drill"))
        await conn.execute(text("CREATE DATABASE hnyzon_restore_drill"))
    bk.restore_postgres(info.path, target.render_as_string(hide_password=False))
    restored = create_async_engine(target.render_as_string(hide_password=False))
    async with restored.connect() as conn:
        assert (await conn.execute(text("select count(*) from decision"))).scalar_one() == 1
    await restored.dispose()
    async with admin.connect() as conn:
        await conn.execute(text("DROP DATABASE hnyzon_restore_drill"))
    await admin.dispose()
    enc = await bk.backup(
        pg.owner_url, tmp_path / "enc", clock, encrypt_key=Fernet.generate_key().decode()
    )
    with pytest.raises(bk.BackupError, match="unencrypted"):
        bk.restore_postgres(enc.path, pg.owner_url)
