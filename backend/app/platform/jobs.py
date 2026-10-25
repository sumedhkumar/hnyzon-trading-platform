"""Scheduled jobs (FR-M12-06): outcome sync, reconciliation, baselines, calibration, weekly review, session brief, backups.

Each tenant x job pair runs on its own schedule (an interval, or a UTC time of day, optionally on one weekday). Every run is stored
in ``job_run`` with its status and a one-line detail, so the UI can always show "last ran at ... : ok/failed ..., next due ...".
A key-value lease keeps two processes from running the same job at once; a job that exceeds its timeout is cancelled and recorded as
failed; a failing job is reported through ``on_failure`` (notifications) and retried at its NEXT scheduled time, never in a hot loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta

from sqlalchemy import select

from app.core.interfaces import Clock, IdGenerator
from app.core.logging import get_logger
from app.platform.db.models import JobRunRow
from app.platform.db.session import Database
from app.platform.kv import KeyValueStore

log = get_logger(__name__)
JobFn = Callable[[uuid.UUID], Awaitable[str]]
OnFailure = Callable[[uuid.UUID, str, str], Awaitable[None]]  # tenant, job name, detail


@dataclass(frozen=True)
class JobSpec:
    name: str
    run: JobFn
    every: timedelta | None = None
    daily_at: time | None = None
    weekday: int | None = None  # 0 = Monday; only with daily_at
    timeout: float = 300.0
    description: str = ""

    def __post_init__(self) -> None:
        if (self.every is None) == (self.daily_at is None):
            raise ValueError(f"job {self.name!r}: give exactly one of 'every' or 'daily_at'")
        if self.weekday is not None and self.daily_at is None:
            raise ValueError(f"job {self.name!r}: 'weekday' needs 'daily_at'")
        if self.weekday is not None and not 0 <= self.weekday <= 6:
            raise ValueError(f"job {self.name!r}: weekday must be 0..6")


def next_due(spec: JobSpec, last_started: datetime | None, now: datetime) -> datetime:
    """When the job should next run. Never run before => due now."""
    if last_started is None:
        return now
    if spec.every is not None:
        return last_started + spec.every
    assert spec.daily_at is not None
    day = last_started.astimezone(UTC).date()
    for offset in range(0, 9):
        candidate = datetime.combine(day + timedelta(days=offset), spec.daily_at, tzinfo=UTC)
        if candidate > last_started and (
            spec.weekday is None or candidate.weekday() == spec.weekday
        ):
            return candidate
    raise AssertionError("unreachable: a weekday occurs within 8 days")  # pragma: no cover


@dataclass(frozen=True)
class JobStatus:
    name: str
    description: str
    last_status: str | None
    last_started: datetime | None
    last_finished: datetime | None
    last_detail: str | None
    next_due: datetime


@dataclass(frozen=True)
class JobResult:
    tenant_id: uuid.UUID
    job: str
    status: str
    detail: str


class JobScheduler:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        ids: IdGenerator,
        kv: KeyValueStore,
        jobs: Sequence[JobSpec],
        *,
        on_failure: OnFailure | None = None,
    ) -> None:
        names = [j.name for j in jobs]
        if len(set(names)) != len(names):
            raise ValueError("job names must be unique")
        self._db, self._clock, self._ids, self._kv = db, clock, ids, kv
        self._jobs = {j.name: j for j in jobs}
        self._on_failure = on_failure

    @property
    def names(self) -> list[str]:
        return list(self._jobs)

    async def _last(self, tenant_id: uuid.UUID, name: str) -> JobRunRow | None:
        async with self._db.session(tenant_id) as s:
            return (
                await s.execute(select(JobRunRow).where(JobRunRow.job == name).order_by(JobRunRow.started_at.desc()).limit(1))
            ).scalar_one_or_none()  # fmt: skip

    async def status(self, tenant_id: uuid.UUID) -> list[JobStatus]:
        now, out = self._clock.now(), []
        for spec in self._jobs.values():
            last = await self._last(tenant_id, spec.name)
            out.append(JobStatus(spec.name, spec.description, last.status if last else None, last.started_at if last else None, last.finished_at if last else None,
                                 last.detail if last else None, next_due(spec, last.started_at if last else None, now)))  # fmt: skip
        return out

    async def tick(self, tenant_ids: Sequence[uuid.UUID]) -> list[JobResult]:
        """Run every job that is due (once). Safe to call from several processes: a lease guards each tenant x job."""
        results: list[JobResult] = []
        now = self._clock.now()
        for tenant_id in tenant_ids:
            for spec in self._jobs.values():
                last = await self._last(tenant_id, spec.name)
                if now < next_due(spec, last.started_at if last else None, now):
                    continue
                result = await self._run(tenant_id, spec)
                if result is not None:
                    results.append(result)
        return results

    async def run_now(self, tenant_id: uuid.UUID, name: str) -> JobResult | None:
        """Manual run from the UI. ``None`` means another process holds the lease (already running)."""
        return await self._run(tenant_id, self._jobs[name])

    async def _run(self, tenant_id: uuid.UUID, spec: JobSpec) -> JobResult | None:
        lease = f"job:{tenant_id}:{spec.name}"
        owner = uuid.uuid4().hex
        if not await self._kv.set_if_absent(lease, owner, ttl=spec.timeout + 30):
            return None
        run_id, started = self._ids.new_id(), self._clock.now()
        try:
            async with self._db.session(tenant_id) as s:
                s.add(
                    JobRunRow(
                        id=run_id,
                        tenant_id=tenant_id,
                        job=spec.name,
                        status="running",
                        started_at=started,
                    )
                )
            try:
                detail = await asyncio.wait_for(spec.run(tenant_id), timeout=spec.timeout)
                status = "ok"
            except TimeoutError:
                status, detail = "failed", f"timed out after {spec.timeout:g}s"
            except Exception as exc:
                status, detail = (
                    "failed",
                    f"{type(exc).__name__}: {getattr(exc, 'message', '')}"[:300],
                )
                log.error("job_failed", job=spec.name, exc_type=type(exc).__name__)
            async with self._db.session(tenant_id) as s:
                row = (
                    await s.execute(select(JobRunRow).where(JobRunRow.id == run_id))
                ).scalar_one()
                row.status, row.detail, row.finished_at = status, detail[:500], self._clock.now()
            if status == "failed" and self._on_failure is not None:
                try:
                    await self._on_failure(tenant_id, spec.name, detail)
                except Exception:
                    log.error("job_failure_callback_failed", job=spec.name)
            return JobResult(tenant_id, spec.name, status, detail)
        finally:
            await self._kv.release_if_owner(lease, owner)

    async def loop(
        self,
        stop: asyncio.Event,
        tenants: Callable[[], Awaitable[Sequence[uuid.UUID]]],
        *,
        interval: float = 30.0,
    ) -> None:
        """The long-running part (a Supervisor service): tick, then wait ``interval`` or until stopped."""
        while not stop.is_set():
            try:
                await self.tick(await tenants())
            except Exception as exc:
                log.error("job_tick_failed", exc_type=type(exc).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=interval)
