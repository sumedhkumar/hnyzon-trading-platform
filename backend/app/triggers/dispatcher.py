"""Trigger dispatcher: single-flight, budgets on release, processing, and the execution gate.

``TriggerProcessor`` is the seam Module 5 fills with context-build + analysts + judge + risk +
execution. Until then ``NoopProcessor`` just marks a trigger judged. Safety properties enforced HERE,
independent of the processor:

* shadow-mode triggers can never reach ``executed`` (``ExecutionGate``);
* a processor crash or timeout blocks the trigger with a named reason (fail closed);
* a trigger interrupted mid-processing is blocked on recovery, never silently re-run (a re-run could
  double-execute).
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

from sqlalchemy import select

from app.core.enums import TriggerMode, TriggerStatus
from app.core.errors import HnyzonError
from app.core.interfaces import Clock
from app.core.logging import correlation, get_logger
from app.core.models import TriggerEvent
from app.platform.db.models import Strategy, TriggerEventRow
from app.triggers.budget import BudgetChecker, BudgetPolicy
from app.triggers.ingest import next_release
from app.triggers.metrics import TriggerMetrics
from app.triggers.queue import TaskQueue, TriggerJob
from app.triggers.singleflight import SingleFlight
from app.triggers.store import TriggerStore, TriggerTx, effective_mode, row_to_event

log = get_logger(__name__)
S = TriggerStatus


class ExecutionForbiddenError(HnyzonError):
    code = "execution_forbidden"


class ExecutionGate:
    """The single rule for 'may this trigger place orders?'. Module 4's executor MUST call ``check``.

    * ai_filter  -> allowed after the judge approves;
    * rules_only -> allowed, but flagged ``ai_reviewed=False`` (budget bypass / explicit bypass);
    * shadow     -> NEVER (the AI judges for A/B measurement only).
    """

    @staticmethod
    def allowed(mode: TriggerMode) -> bool:
        return mode is not TriggerMode.SHADOW

    @classmethod
    def check(cls, mode: TriggerMode, trigger_id: object = None) -> None:
        if not cls.allowed(mode):
            raise ExecutionForbiddenError(
                f"trigger {trigger_id}: mode '{mode.value}' may never place orders",
                missing_input=f"execution_mode:{mode.value}",
            )


@dataclass(frozen=True)
class ProcessContext:
    mode: TriggerMode  # effective mode (a budget bypass downgrades ai_filter to rules_only)
    allow_execution: bool
    ai_review: bool  # False => skip the LLM (rules_only); shadow still judges but does not gate
    bypass_reason: str | None
    correlation_id: str


@dataclass(frozen=True)
class ProcessResult:
    status: Literal["judged", "blocked", "executed"]
    reason: str | None = None


@runtime_checkable
class TriggerProcessor(Protocol):
    async def process(self, event: TriggerEvent, ctx: ProcessContext) -> ProcessResult: ...


class NoopProcessor:
    """Placeholder until Module 5: records that the trigger was seen and judged nothing."""

    async def process(self, event: TriggerEvent, ctx: ProcessContext) -> ProcessResult:
        return ProcessResult("judged", "no processor configured (noop)")


@dataclass(frozen=True)
class HandleResult:
    outcome: Literal["missing", "ignored", "processed", "waiting", "queued", "timeout"]
    status: str | None = None
    reason: str | None = None


class Dispatcher:
    def __init__(
        self,
        store: TriggerStore,
        queue: TaskQueue,
        singleflight: SingleFlight,
        processor: TriggerProcessor,
        clock: Clock,
        *,
        budget: BudgetChecker | None = None,
        default_per_hour: int = 30,
        default_usd_per_day: Any = 5,
        processor_timeout: float = 300.0,
        requeue_delay: float = 2.0,
        max_wait_seconds: float = 600.0,
        metrics: TriggerMetrics | None = None,
    ) -> None:
        self._store, self._queue, self._sf = store, queue, singleflight
        self._processor, self._clock = processor, clock
        self._budget = budget or BudgetChecker()
        self._per_hour, self._usd = default_per_hour, default_usd_per_day
        self._timeout, self._requeue, self._max_wait = (
            processor_timeout,
            requeue_delay,
            max_wait_seconds,
        )
        self._metrics = metrics

    def _count(self, status: TriggerStatus) -> None:
        if self._metrics is not None:
            self._metrics.status.labels(status.value).inc()

    # ---- the unit of work ----------------------------------------------------------------------
    async def handle(self, job: TriggerJob) -> HandleResult:
        """Idempotent: redelivery of a finished trigger is a no-op (at-least-once queue)."""
        early: HandleResult | None = None
        requeue_after: float | None = None
        run: tuple[TriggerEvent, TriggerMode, str | None] | None = None
        async with self._store.tx(job.tenant_id) as tx:
            row = await tx.by_id(job.trigger_id)
            if row is None:
                early = HandleResult("missing")
            elif TriggerStatus(row.status) not in (S.RECEIVED, S.QUEUED):
                early = HandleResult("ignored", row.status, f"already {row.status}")
            else:
                strategy = (
                    await tx.session.execute(select(Strategy).where(Strategy.id == row.strategy_id))
                ).scalar_one()
                if not await self._sf.try_acquire(job.tenant_id, row.instrument, row.id):
                    early, requeue_after = await self._wait(tx, row, strategy)
                else:
                    early = await self._admit(tx, row, strategy)  # None => admitted, go process
                    if early is None:
                        run = (row_to_event(row), effective_mode(row),
                               row.status_reason if row.mode_override else None)  # fmt: skip
                    else:  # still over budget: give the lease back and wait for the window
                        await self._sf.release(job.tenant_id, row.instrument, row.id)
                        requeue_after = self._seconds_until_release(row)
        if requeue_after is not None:
            await self._queue.enqueue(job, delay=requeue_after)
        if early is not None or run is None:
            return early or HandleResult("ignored")
        return await self._run(job, *run)

    async def _wait(
        self, tx: TriggerTx, row: TriggerEventRow, strategy: Strategy
    ) -> tuple[HandleResult, float | None]:
        holder = await self._sf.holder(row.tenant_id, row.instrument)
        if (
            holder == row.id
        ):  # a duplicate delivery of the job that is running right now: nothing to wait for, nothing to change
            return HandleResult(
                "ignored", row.status, "this trigger is already being processed"
            ), None
        reason = f"waiting for in-flight run {holder} on {row.instrument}"
        waited = (self._clock.now() - (row.queued_at or row.received_at)).total_seconds()
        if waited > self._max_wait:
            await tx.transition(
                row, S.BLOCKED, f"single_flight_timeout: {reason} for {int(waited)}s"
            )
            self._count(S.BLOCKED)
            return HandleResult("timeout", row.status, row.status_reason), None
        if TriggerStatus(row.status) is S.RECEIVED:
            await tx.transition(row, S.QUEUED, reason)
            self._count(S.QUEUED)
        if (strategy.config or {}).get("single_flight", "queue") == "coalesce":
            older = (
                (
                    await tx.session.execute(
                        select(TriggerEventRow).where(
                            TriggerEventRow.strategy_id == row.strategy_id,
                            TriggerEventRow.instrument == row.instrument,
                            TriggerEventRow.status == S.QUEUED.value,
                            TriggerEventRow.id != row.id,
                            TriggerEventRow.received_at < row.received_at,
                        )
                    )
                )
                .scalars()
                .all()
            )
            for stale in older:  # keep only the newest waiting trigger
                await tx.transition(
                    stale,
                    S.DEDUPED,
                    f"coalesced into newer trigger {row.id}",
                    coalesced_into=row.id,
                )
                self._count(S.DEDUPED)
        return HandleResult("waiting", row.status, reason), self._requeue

    async def _admit(
        self, tx: TriggerTx, row: TriggerEventRow, strategy: Strategy
    ) -> HandleResult | None:
        """Lease held: re-check the budget for released events, then move to processing."""
        now = self._clock.now()
        if TriggerStatus(row.status) is S.QUEUED and row.mode_override is None:
            policy = BudgetPolicy.from_config(
                strategy.config, default_per_hour=self._per_hour, default_usd_per_day=self._usd
            )
            decision = await self._budget.check(
                tx.session, row.tenant_id, row.strategy_id, now, policy
            )
            if not decision.ok:
                release = decision.release_at.isoformat() if decision.release_at else None
                row.raw = {**row.raw, "_hnyzon": {"release_at": release, "budget": decision.kind}}
                row.status_reason = decision.reason
                return HandleResult("queued", row.status, decision.reason)
        await tx.transition(
            row, S.PROCESSING, row.status_reason if row.mode_override else None,
            admitted_at=None if row.mode_override else now,
        )  # fmt: skip
        self._count(S.PROCESSING)
        return None

    def _seconds_until_release(self, row: TriggerEventRow) -> float:
        release = next_release(row.raw or {})
        if release is None:
            return self._requeue * 30
        return max(1.0, (release - self._clock.now()).total_seconds())

    async def _run(
        self, job: TriggerJob, event: TriggerEvent, mode: TriggerMode, bypass: str | None
    ) -> HandleResult:
        heartbeat = asyncio.create_task(self._keep_lease(job, event.instrument))
        try:
            with correlation(str(job.trigger_id).replace("-", "")) as cid:
                ctx = ProcessContext(
                    mode=mode, allow_execution=ExecutionGate.allowed(mode),
                    ai_review=mode is not TriggerMode.RULES_ONLY, bypass_reason=bypass, correlation_id=cid,
                )  # fmt: skip
                try:
                    result = await asyncio.wait_for(
                        self._processor.process(event, ctx), self._timeout
                    )
                except TimeoutError:
                    result = ProcessResult(
                        "blocked", f"processor_timeout after {self._timeout:.0f}s"
                    )
                except Exception as exc:
                    log.error(
                        "processor_failed",
                        trigger_id=str(job.trigger_id),
                        exc_type=type(exc).__name__,
                    )
                    result = ProcessResult("blocked", f"processor_error:{type(exc).__name__}")
                final = await self._finish(job, mode, result)
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
            await self._sf.release(job.tenant_id, event.instrument, job.trigger_id)
        return final

    async def _finish(
        self, job: TriggerJob, mode: TriggerMode, result: ProcessResult
    ) -> HandleResult:
        status, reason = result.status, result.reason
        if status == "executed":
            try:
                ExecutionGate.check(mode, job.trigger_id)
            except ExecutionForbiddenError as exc:
                log.error(
                    "execution_forbidden_blocked", trigger_id=str(job.trigger_id), mode=mode.value
                )
                status, reason = "blocked", f"execution_forbidden:{mode.value} ({exc.message})"
        async with self._store.tx(job.tenant_id) as tx:
            row = await tx.by_id(job.trigger_id)
            assert row is not None
            if status == "blocked":
                await tx.transition(row, S.BLOCKED, reason)
                self._count(S.BLOCKED)
            else:
                await tx.transition(row, S.JUDGED, reason)
                self._count(S.JUDGED)
                if status == "executed":
                    await tx.transition(row, S.EXECUTED, reason)
                    self._count(S.EXECUTED)
            return HandleResult("processed", row.status, row.status_reason)

    async def _keep_lease(self, job: TriggerJob, instrument: str) -> None:
        while True:
            await asyncio.sleep(60.0)
            await self._sf.heartbeat(job.tenant_id, instrument, job.trigger_id)

    # ---- housekeeping -------------------------------------------------------------------------
    async def release_due(self, tenant_ids: list[uuid.UUID]) -> int:
        """Re-enqueue budget-queued triggers whose window has rolled over (oldest first)."""
        now = self._clock.now()
        released = 0
        for tenant_id in tenant_ids:
            async with self._store.tx(tenant_id) as tx:
                rows = (
                    (
                        await tx.session.execute(
                            select(TriggerEventRow)
                            .where(TriggerEventRow.status == S.QUEUED.value)
                            .order_by(TriggerEventRow.received_at)
                        )
                    )
                    .scalars()
                    .all()
                )
                due = [
                    r.id
                    for r in rows
                    if (rel := next_release(r.raw or {})) is not None and rel <= now
                ]
            for trigger_id in due:
                await self._queue.enqueue(TriggerJob(tenant_id, trigger_id))
                released += 1
        return released

    async def recover(self, tenant_ids: list[uuid.UUID]) -> dict[str, int]:
        """After a restart: re-enqueue unfinished work; block anything interrupted mid-processing."""
        counts = {"requeued": 0, "interrupted": 0}
        for tenant_id in tenant_ids:
            to_enqueue: list[uuid.UUID] = []
            async with self._store.tx(tenant_id) as tx:
                rows = (
                    (
                        await tx.session.execute(
                            select(TriggerEventRow).where(
                                TriggerEventRow.status.in_(
                                    [S.RECEIVED.value, S.QUEUED.value, S.PROCESSING.value]
                                )
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for row in rows:
                    if row.status == S.PROCESSING.value:
                        await tx.transition(
                            row,
                            S.BLOCKED,
                            "interrupted: worker stopped during processing; re-trigger manually",
                        )
                        counts["interrupted"] += 1
                    else:
                        to_enqueue.append(row.id)
            for trigger_id in to_enqueue:
                await self._queue.enqueue(TriggerJob(tenant_id, trigger_id))
                counts["requeued"] += 1
        return counts

    async def run(self, stop: asyncio.Event, *, poll: float = 1.0) -> None:
        """Pull loop for the in-memory queue (Arq deployments call ``handle`` from the Arq worker)."""
        while not stop.is_set():
            job = await self._queue.dequeue(timeout=poll)
            if job is not None:
                try:
                    await self.handle(job)
                except Exception:
                    log.error("dispatcher_handle_failed", trigger_id=str(job.trigger_id))
            await asyncio.sleep(0)
