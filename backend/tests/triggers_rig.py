"""Shared wiring for trigger-engine tests: a full pipeline over a real (SQLite or Postgres) database."""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.core.clock import FakeClock, SequentialIdGenerator
from app.core.config import load_settings
from app.core.instruments import InstrumentMaster
from app.data.market_hours import HolidayCalendar, MarketHours
from app.platform.db import models as m
from app.platform.db.session import Database
from app.platform.kv import InMemoryKV
from app.triggers.bus import InMemoryBus, StatusEvent
from app.triggers.dispatcher import Dispatcher, NoopProcessor, ProcessContext, ProcessResult
from app.triggers.ingest import IngestResult, TriggerIngestor
from app.triggers.normalize import NormalizedSignal, normalize_webhook
from app.triggers.queue import InMemoryQueue, TriggerJob
from app.triggers.singleflight import SingleFlight
from app.triggers.store import TriggerStore
from tests.dbutil import u

TENANT = u(9001)


class SpyProcessor:
    """Records every call; behaviour is injected per test."""

    def __init__(
        self, behaviour: Callable[[Any, ProcessContext], Awaitable[ProcessResult]] | None = None
    ) -> None:
        self.calls: list[tuple[Any, ProcessContext]] = []
        self._behaviour = behaviour

    async def process(self, event: Any, ctx: ProcessContext) -> ProcessResult:
        self.calls.append((event, ctx))
        if self._behaviour is not None:
            return await self._behaviour(event, ctx)
        return await NoopProcessor().process(event, ctx)


class Rig:
    def __init__(
        self, db: Database, clock: FakeClock, processor: Any = None, **dispatcher_kw: Any
    ) -> None:
        self.db, self.clock = db, clock
        self.ids = SequentialIdGenerator(10_000)
        self.kv = InMemoryKV(clock)
        self.queue = InMemoryQueue(clock)
        self.bus = InMemoryBus()
        self.store = TriggerStore(db, clock, self.ids, self.bus)
        self.master = InstrumentMaster.from_yaml()
        self.hours = MarketHours(HolidayCalendar.from_yaml())
        self.settings = load_settings()
        self.sf = SingleFlight(self.kv)
        self.processor = processor or SpyProcessor()
        self.ingestor = TriggerIngestor(
            self.store, self.queue, self.kv, self.master, self.hours, self.settings, clock, self.ids
        )
        self.dispatcher = Dispatcher(
            self.store, self.queue, self.sf, self.processor, clock, **dispatcher_kw
        )

    async def setup(self) -> Rig:
        # Monday 12:00 UTC: forex open, and the default 09:xx bar times are safely in the past
        self.clock.set(datetime(2026, 1, 5, 12, 0, tzinfo=UTC))
        async with self.db.session(TENANT) as s:
            s.add(m.Tenant(id=TENANT, name="acme", created_at=self.clock.now()))
        return self

    async def strategy(
        self,
        name: str = "gold",
        *,
        instrument: str = "XAUUSD",
        timeframe: str = "M15",
        state: str = "paper",
        mode: str = "ai_filter",
        config: dict[str, Any] | None = None,
    ) -> uuid.UUID:
        sid = self.ids.new_id()
        async with self.db.session(TENANT) as s:
            s.add(
                m.Strategy(
                    id=sid, tenant_id=TENANT, name=name, instrument=instrument, timeframe=timeframe,
                    trigger_mode=mode, state=state, config=config or {}, created_at=self.clock.now(),
                )
            )  # fmt: skip
        return sid

    def signal(
        self,
        strategy: str = "gold",
        *,
        ticker: str = "XAUUSD",
        action: str | None = "buy",
        interval: str = "15",
        time: str | None = "2026-01-05T09:00:00Z",
        **extra: Any,
    ) -> NormalizedSignal:
        body: dict[str, Any] = {
            "strategy": strategy,
            "ticker": ticker,
            "interval": interval,
            **extra,
        }
        if action is not None:
            body["action"] = action
        if time is not None:
            body["time"] = time
        return normalize_webhook(json.dumps(body).encode(), self.master, self.clock.now())

    async def ingest(self, strategy: str = "gold", **kw: Any) -> IngestResult:
        return await self.ingestor.ingest(TENANT, self.signal(strategy, **kw))

    async def row(self, trigger_id: uuid.UUID) -> m.TriggerEventRow:
        async with self.db.session(TENANT) as s:
            return (
                await s.execute(select(m.TriggerEventRow).where(m.TriggerEventRow.id == trigger_id))
            ).scalar_one()

    async def rows(self) -> list[m.TriggerEventRow]:
        async with self.db.session(TENANT) as s:
            return list(
                (
                    await s.execute(
                        select(m.TriggerEventRow).order_by(m.TriggerEventRow.received_at)
                    )
                ).scalars()
            )

    async def history(self, trigger_id: uuid.UUID) -> list[tuple[str | None, str]]:
        async with self.db.session(TENANT) as s:
            rows = (
                await s.execute(
                    select(m.TriggerStatusHistory)
                    .where(m.TriggerStatusHistory.trigger_id == trigger_id)
                    .order_by(m.TriggerStatusHistory.seq)
                )
            ).scalars()
            return [(r.from_status, r.to_status) for r in rows]

    async def run_queue(self) -> list[Any]:
        """Handle every job that is ready now (jobs enqueued meanwhile with a delay stay queued)."""
        out = []
        for job in self.queue.drain():
            out.append(await self.dispatcher.handle(job))
        return out

    def job(self, trigger_id: uuid.UUID) -> TriggerJob:
        return TriggerJob(TENANT, trigger_id)


async def collect(sub: Any, n: int) -> list[StatusEvent]:
    out: list[StatusEvent] = []
    async for event in sub.events():
        out.append(event)
        if len(out) == n:
            break
    return out


T0 = datetime(2026, 1, 5, 9, 0, tzinfo=__import__("datetime").UTC)
