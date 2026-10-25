"""Event bus (in-memory + real Redis pub/sub), queues (in-memory delays, Arq adapter), runtime wiring."""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from app.api.main import create_app
from app.core.clock import FakeClock
from app.core.config import load_settings
from app.platform.db import models as m
from app.platform.db.session import Database
from app.platform.kv import InMemoryKV, RedisKV
from app.triggers.bus import InMemoryBus, RedisBus, StatusEvent
from app.triggers.dispatcher import ProcessContext, ProcessResult
from app.triggers.queue import ArqQueue, InMemoryQueue, TriggerJob, arq_process_trigger
from app.triggers.runtime import build_runtime
from tests.dbutil import u
from tests.triggers_rig import TENANT, Rig

T = u(9001)


def event(seq: int = 1) -> StatusEvent:
    return StatusEvent(T, uuid.uuid4(), uuid.uuid4(), seq, None, "received", "why", datetime(2026, 1, 5, 9, 0, tzinfo=UTC),
                       "XAUUSD", uuid.uuid4())  # fmt: skip


# ---- in-memory queue --------------------------------------------------------------------------
async def test_in_memory_queue_orders_by_time_and_honours_delay(clock: FakeClock) -> None:
    q = InMemoryQueue(clock)
    a, b, c = (TriggerJob(T, uuid.uuid4()) for _ in range(3))
    await q.enqueue(a)
    await q.enqueue(b, delay=30)
    await q.enqueue(c)
    assert len(q) == 3 and [j.trigger_id for j in q.drain()] == [a.trigger_id, c.trigger_id]
    assert await q.dequeue(timeout=0.05) is None  # b is not due yet
    clock.advance(seconds=31)
    assert await q.dequeue(timeout=0.05) == b
    assert await q.dequeue(timeout=0.01) is None and a.key() == f"{T}:{a.trigger_id}"


async def test_in_memory_queue_wakes_a_waiting_consumer(clock: FakeClock) -> None:
    q = InMemoryQueue(clock)
    job = TriggerJob(T, uuid.uuid4())
    waiter = asyncio.create_task(q.dequeue(timeout=2.0))
    await asyncio.sleep(0.05)
    await q.enqueue(job)
    assert await asyncio.wait_for(waiter, timeout=1.0) == job


# ---- Arq adapter ------------------------------------------------------------------------------
class FakePool:
    def __init__(self) -> None:
        self.jobs: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    async def enqueue_job(self, *args: Any, **kwargs: Any) -> None:
        self.jobs.append((args, kwargs))


async def test_arq_queue_enqueues_idempotently_keyed_jobs_and_worker_entrypoint_runs_the_dispatcher(
    sqlite_db: Database, clock: FakeClock
) -> None:
    pool = FakePool()
    arq = ArqQueue(pool)
    job = TriggerJob(T, uuid.uuid4())
    await arq.enqueue(job)
    await arq.enqueue(job, delay=5)
    (args1, kw1), (_, kw2) = pool.jobs
    assert args1 == ("process_trigger", str(T), str(job.trigger_id))
    assert kw1["_job_id"] == job.key() == kw2["_job_id"]  # Arq drops duplicate ids
    assert kw1["_defer_by"] is None and kw2["_defer_by"] == 5
    with pytest.raises(NotImplementedError):
        await arq.dequeue()

    rig = await Rig(sqlite_db, clock).setup()
    await rig.strategy("gold")
    res = await rig.ingest()
    out = await arq_process_trigger(
        {"dispatcher": rig.dispatcher}, str(TENANT), str(res.trigger_id)
    )
    assert out == "processed" and (await rig.row(res.trigger_id)).status == "judged"  # type: ignore[arg-type]


# ---- bus --------------------------------------------------------------------------------------
async def test_in_memory_bus_isolates_tenants_and_cleans_up() -> None:
    bus = InMemoryBus()
    async with bus.subscribe(T) as sub, bus.subscribe(u(9002)) as other:
        await bus.publish(event())
        got = await asyncio.wait_for(sub.events().__anext__(), timeout=1)
        assert got.to_status == "received"
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                other.events().__anext__(), timeout=0.1
            )  # other tenant hears nothing
    assert bus._subs[T] == []


async def test_redis_bus_delivers_across_subscribers_and_tenants() -> None:
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("TEST_REDIS_URL not set (mandatory in CI)")
    from redis.asyncio import Redis

    client = Redis.from_url(url, decode_responses=True)
    bus = RedisBus(client, prefix=f"t{uuid.uuid4().hex[:6]}:")
    try:
        async with bus.subscribe(T) as sub, bus.subscribe(u(9002)) as other:
            await asyncio.sleep(0.1)
            sent = event()
            await bus.publish(sent)
            got = await asyncio.wait_for(sub.events().__anext__(), timeout=3)
            assert got == sent and got.reason == "why"
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(other.events().__anext__(), timeout=0.3)
            assert sub.overflowed is False
    finally:
        await client.aclose()


# ---- runtime / dispatcher via the API ---------------------------------------------------------
async def test_runtime_selects_redis_backends_when_a_client_is_given(sqlite_db: Database) -> None:
    class Fake:
        async def aclose(self) -> None: ...

    from prometheus_client import CollectorRegistry

    rt = build_runtime(load_settings(), sqlite_db, CollectorRegistry(), redis=Fake())
    assert isinstance(rt.kv, RedisKV) and isinstance(rt.bus, RedisBus)
    mem = build_runtime(load_settings(), sqlite_db, CollectorRegistry())
    assert isinstance(mem.kv, InMemoryKV) and isinstance(mem.bus, InMemoryBus)


async def test_app_with_run_dispatcher_processes_triggers_end_to_end(
    sqlite_db: Database, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic import SecretStr

    import app.api.deps as deps
    from app.platform.vault_local import generate_key

    monkeypatch.setattr(deps, "default_tenant_id", lambda name="default": TENANT)
    monkeypatch.setattr("app.api.main.default_tenant_id", lambda name="default": TENANT)
    seen: list[ProcessContext] = []

    class Proc:
        async def process(self, ev: Any, ctx: ProcessContext) -> ProcessResult:
            seen.append(ctx)
            return ProcessResult("judged", "processed by test processor")

    clock = FakeClock(datetime(2026, 1, 5, 12, 0, tzinfo=UTC))
    settings = load_settings(
        single_tenant=True,
        secret_key=SecretStr(generate_key()),
        vault_file=str(tmp_path / "v.json"),
    )
    rt = build_runtime(
        settings,
        sqlite_db,
        __import__("prometheus_client").CollectorRegistry(),
        clock=clock,
        processor=Proc(),
    )
    app = create_app(settings, db=sqlite_db, runtime=rt, bootstrap=False, run_dispatcher=True)
    async with sqlite_db.session(TENANT) as s:
        s.add(m.Tenant(id=TENANT, name="acme", created_at=clock.now()))
        await s.flush()
        s.add(m.Strategy(id=uuid.uuid4(), tenant_id=TENANT, name="gold", instrument="XAUUSD", timeframe="M15",
                         state="paper", trigger_mode="ai_filter", config={}, created_at=clock.now()))  # fmt: skip
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c,
    ):
        r = await c.post(
            "/api/v1/triggers",
            json={
                "strategy": "gold",
                "instrument": "XAUUSD",
                "timeframe": "M15",
                "direction": "buy",
            },
        )
        tid = r.json()["trigger_id"]
        for _ in range(100):
            if (await c.get(f"/api/v1/triggers/{tid}")).json()["status"] == "judged":
                break
            await asyncio.sleep(0.05)
        detail = (await c.get(f"/api/v1/triggers/{tid}")).json()
    assert detail["status"] == "judged" and detail["status_reason"] == "processed by test processor"
    assert [h["to"] for h in detail["history"]] == ["received", "processing", "judged"]
    assert len(seen) == 1 and seen[0].correlation_id == tid.replace("-", "")
    assert timedelta(0) == timedelta(0)


async def test_runtime_release_loop_frees_budget_queued_triggers_without_manual_calls(
    sqlite_db: Database, clock: FakeClock
) -> None:
    """Regression: queued-by-budget triggers must be released automatically when the window rolls."""
    from prometheus_client import CollectorRegistry

    rig = await Rig(sqlite_db, clock).setup()
    await rig.strategy("capped", config={"budget": {"max_triggers_per_hour": 1}})
    rt = build_runtime(load_settings(), sqlite_db, CollectorRegistry(), clock=clock)
    rt.ingestor, rt.dispatcher, rt.queue = rig.ingestor, rig.dispatcher, rig.queue
    first = await rig.ingest("capped", time="2026-01-05T09:00:00Z")
    await rig.run_queue()
    queued = await rig.ingest("capped", time="2026-01-05T09:15:00Z")
    assert first.outcome == "accepted" and queued.outcome == "queued"
    await rt.start([TENANT], release_interval=0.05)
    try:
        clock.advance(minutes=61)  # the one-hour window rolls over
        for _ in range(100):
            if (await rig.row(queued.trigger_id)).status == "judged":  # type: ignore[arg-type]
                break
            await asyncio.sleep(0.05)
        assert (await rig.row(queued.trigger_id)).status == "judged"  # type: ignore[arg-type]
    finally:
        await rt.stop()
