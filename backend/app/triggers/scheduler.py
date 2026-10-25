"""Cron / session-open trigger sources (FR-M2-01) behind a ``JobBackend`` seam.

``APSchedulerBackend`` is the single-node default. Every fire produces a scheduled-bar
``NormalizedSignal`` (bar_time = the fire time floored to the strategy's timeframe) so a re-run, a
restart that re-fires the same minute, or two nodes both firing all collapse into ONE trigger via the
normal dedupe path. Job definitions are plain data so a distributed backend (Arq cron) can implement
the same Protocol later.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, time
from typing import Any, Literal, Protocol, runtime_checkable
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from app.core.enums import Side, TriggerSource
from app.core.errors import HnyzonError
from app.core.instruments import InstrumentMaster
from app.core.interfaces import Clock
from app.core.logging import get_logger
from app.data.market_hours import MarketHours
from app.triggers.ingest import IngestResult, TriggerIngestor
from app.triggers.normalize import NormalizedSignal, normalize_scheduled

log = get_logger(__name__)


class ScheduleError(HnyzonError):
    code = "schedule_error"


@dataclass(frozen=True)
class ScheduledJob:
    job_id: str
    tenant_id: uuid.UUID
    strategy_ref: str
    instrument: str
    timeframe: str
    kind: Literal["cron", "session_open"]
    cron: str | None = None  # 5-field crontab, evaluated in `timezone`
    timezone: str = "UTC"
    calendar: str | None = None  # session_open: the market calendar id (e.g. nse_cash)
    session_open: time | None = None  # session_open: local time of the open
    direction: Side | None = None


def cron_for_session_open(local_open: time, weekdays: str = "mon-fri") -> str:
    return f"{local_open.minute} {local_open.hour} * * {weekdays}"


def validate_cron(expr: str, tz: str = "UTC") -> None:
    try:
        CronTrigger.from_crontab(expr, timezone=ZoneInfo(tz))
    except (ValueError, KeyError) as exc:
        raise ScheduleError(f"invalid cron {expr!r}: {exc}", missing_input="cron") from exc


def next_fire_times(expr: str, tz: str, after: datetime, count: int = 3) -> list[datetime]:
    """Deterministic next-N computation used by the UI preview and by the tests."""
    trigger = CronTrigger.from_crontab(expr, timezone=ZoneInfo(tz))
    out: list[datetime] = []
    prev: datetime | None = None
    cursor = after
    for _ in range(count):
        nxt = trigger.get_next_fire_time(prev, cursor)
        if nxt is None:
            break
        out.append(nxt)
        prev, cursor = nxt, nxt
    return out


@runtime_checkable
class JobBackend(Protocol):
    def schedule(
        self, job: ScheduledJob, callback: Callable[[ScheduledJob, datetime], Awaitable[None]]
    ) -> None: ...

    def remove(self, job_id: str) -> None: ...

    def start(self) -> None: ...

    async def shutdown(self) -> None: ...


class APSchedulerBackend:
    def __init__(self, scheduler: AsyncIOScheduler | None = None) -> None:
        self._sched = scheduler or AsyncIOScheduler(timezone="UTC")

    def schedule(
        self, job: ScheduledJob, callback: Callable[[ScheduledJob, datetime], Awaitable[None]]
    ) -> None:
        if job.cron is None:
            raise ScheduleError("job has no cron expression", missing_input="cron")
        trigger = CronTrigger.from_crontab(job.cron, timezone=ZoneInfo(job.timezone))

        async def fire() -> None:
            await callback(
                job, datetime.now(ZoneInfo("UTC"))
            )  # wall clock only at the process edge

        self._sched.add_job(fire, trigger, id=job.job_id, replace_existing=True, misfire_grace_time=60,
                            coalesce=True, max_instances=1)  # fmt: skip

    def remove(self, job_id: str) -> None:
        if self._sched.get_job(job_id) is not None:
            self._sched.remove_job(job_id)

    def start(self) -> None:
        if not self._sched.running:
            self._sched.start()

    async def shutdown(self) -> None:
        if self._sched.running:
            self._sched.shutdown(wait=False)

    def job_ids(self) -> list[str]:
        return [j.id for j in self._sched.get_jobs()]


class TriggerScheduler:
    """Registers jobs and turns each fire into an ingest call."""

    def __init__(
        self,
        backend: JobBackend,
        ingestor: TriggerIngestor,
        master: InstrumentMaster,
        hours: MarketHours,
        clock: Clock,
    ) -> None:
        self._backend, self._ingestor, self._master, self._hours, self._clock = (
            backend,
            ingestor,
            master,
            hours,
            clock,
        )
        self._jobs: dict[str, ScheduledJob] = {}

    def add(self, job: ScheduledJob) -> ScheduledJob:
        if job.kind == "session_open":
            if job.session_open is None or job.calendar is None:
                raise ScheduleError(
                    "session_open needs `calendar` and `session_open`", missing_input="session_open"
                )
            job = ScheduledJob(**{**job.__dict__, "cron": cron_for_session_open(job.session_open)})
        elif job.cron is None:
            raise ScheduleError("cron job needs a `cron` expression", missing_input="cron")
        validate_cron(job.cron or "", job.timezone)
        self._master.normalize(job.instrument)  # fail early on unknown instruments
        self._jobs[job.job_id] = job
        self._backend.schedule(job, self._on_fire)
        return job

    def remove(self, job_id: str) -> None:
        self._jobs.pop(job_id, None)
        self._backend.remove(job_id)

    def jobs(self) -> list[ScheduledJob]:
        return list(self._jobs.values())

    def signal_for(self, job: ScheduledJob, fire_time: datetime) -> NormalizedSignal:
        return normalize_scheduled(
            job.strategy_ref, job.instrument, job.timeframe, fire_time, self._master,
            source=TriggerSource.CRON, direction=job.direction,
            raw={"scheduler": job.job_id, "kind": job.kind},
        )  # fmt: skip

    async def _on_fire(self, job: ScheduledJob, fire_time: datetime) -> None:
        await self.fire(job, fire_time)

    async def fire(self, job: ScheduledJob, fire_time: datetime) -> IngestResult | None:
        """Called by the backend. A session-open job fires only if the market is actually open."""
        if job.kind == "session_open" and job.calendar is not None:
            status = self._hours.status(job.calendar, fire_time)
            if not status.open:
                log.info("session_open_skipped", job=job.job_id, reason=status.reason)
                return None
        try:
            return await self._ingestor.ingest(job.tenant_id, self.signal_for(job, fire_time))
        except HnyzonError as exc:  # a bad job must never kill the scheduler loop
            log.error(
                "scheduled_trigger_rejected",
                job=job.job_id,
                code=exc.code,
                reason=exc.missing_input,
            )
            return None

    def start(self) -> None:
        self._backend.start()

    async def shutdown(self) -> None:
        await self._backend.shutdown()


def to_dict(job: ScheduledJob) -> dict[str, Any]:
    return {**job.__dict__, "tenant_id": str(job.tenant_id), "direction": job.direction.value if job.direction else None,
            "session_open": job.session_open.isoformat() if job.session_open else None}  # fmt: skip
