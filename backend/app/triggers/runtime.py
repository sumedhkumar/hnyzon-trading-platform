"""Wires the trigger engine together (one place, used by the API factory and by tests)."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.clock import SystemClock, UuidGenerator
from app.core.config import Settings
from app.core.instruments import InstrumentMaster
from app.core.interfaces import Clock, IdGenerator, KeyVault
from app.core.logging import get_logger
from app.data.market_hours import HolidayCalendar, MarketHours
from app.platform.db.session import Database
from app.platform.kv import InMemoryKV, KeyValueStore, RedisKV
from app.platform.vault_factory import build_vault
from app.triggers.auth import WebhookAuthenticator
from app.triggers.bus import EventBus, InMemoryBus, RedisBus
from app.triggers.dispatcher import Dispatcher, NoopProcessor, TriggerProcessor
from app.triggers.ingest import PlanGuard, TriggerIngestor
from app.triggers.metrics import TriggerMetrics
from app.triggers.queue import InMemoryQueue, TaskQueue
from app.triggers.ratelimit import RateLimiter
from app.triggers.singleflight import SingleFlight
from app.triggers.store import TriggerStore

log = get_logger(__name__)


@dataclass
class TriggerRuntime:
    clock: Clock
    ids: IdGenerator
    kv: KeyValueStore
    bus: EventBus
    queue: TaskQueue
    vault: KeyVault
    master: InstrumentMaster
    hours: MarketHours
    store: TriggerStore
    ingestor: TriggerIngestor
    dispatcher: Dispatcher
    authenticator: WebhookAuthenticator
    limiter: RateLimiter
    metrics: TriggerMetrics
    _task: asyncio.Task[None] | None = None
    _release_task: asyncio.Task[None] | None = None
    _stop: asyncio.Event | None = None

    async def start(self, tenant_ids: list[Any], *, release_interval: float = 30.0) -> None:
        """Recover unfinished work, start the dispatcher loop and the budget-release loop."""
        await self.dispatcher.recover(tenant_ids)
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self.dispatcher.run(self._stop))
        self._release_task = asyncio.create_task(self._release_loop(tenant_ids, release_interval))

    async def _release_loop(self, tenant_ids: list[Any], interval: float) -> None:
        """Budget-queued triggers must be released when their window rolls over, or they starve."""
        assert self._stop is not None
        while not self._stop.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            if self._stop.is_set():
                break
            try:
                await self.dispatcher.release_due(tenant_ids)
            except Exception:
                log.error("budget_release_failed")

    async def stop(self) -> None:
        if self._stop is not None:
            self._stop.set()
        for task in (self._task, self._release_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._task = self._release_task = None


def build_runtime(
    settings: Settings,
    db: Database,
    metrics_registry: Any,
    *,
    redis: Any | None = None,
    clock: Clock | None = None,
    ids: IdGenerator | None = None,
    processor: TriggerProcessor | None = None,
    vault: KeyVault | None = None,
    kv: KeyValueStore | None = None,
    queue: TaskQueue | None = None,
    plan_guard: PlanGuard | None = None,
) -> TriggerRuntime:
    clock = clock or SystemClock()
    ids = ids or UuidGenerator()
    kv = kv or (RedisKV(redis) if redis is not None else InMemoryKV(clock))
    bus: EventBus = RedisBus(redis) if redis is not None else InMemoryBus()
    queue = queue or InMemoryQueue(clock)
    if vault is None:
        vault = build_vault(settings)
    master = InstrumentMaster.from_yaml()
    holidays = (
        HolidayCalendar.from_yaml(Path(settings.nse_holidays_file))
        if settings.nse_holidays_file
        else HolidayCalendar.from_yaml()
    )
    hours = MarketHours(holidays)
    metrics = TriggerMetrics(metrics_registry)
    store = TriggerStore(db, clock, ids, bus)
    ingestor = TriggerIngestor(
        store,
        queue,
        kv,
        master,
        hours,
        settings,
        clock,
        ids,
        metrics=metrics,
        plan_guard=plan_guard,
    )
    dispatcher = Dispatcher(
        store, queue, SingleFlight(kv), processor or NoopProcessor(), clock,
        default_per_hour=settings.trigger_default_max_per_hour,
        default_usd_per_day=settings.llm_default_max_usd_per_day, metrics=metrics,
    )  # fmt: skip
    return TriggerRuntime(
        clock=clock, ids=ids, kv=kv, bus=bus, queue=queue, vault=vault, master=master, hours=hours,
        store=store, ingestor=ingestor, dispatcher=dispatcher,
        authenticator=WebhookAuthenticator(
            db, vault, kv, clock, replay_window_seconds=settings.webhook_replay_window_seconds,
            max_body_bytes=settings.webhook_max_body_bytes,
        ),
        limiter=RateLimiter(kv, clock), metrics=metrics,
    )  # fmt: skip
