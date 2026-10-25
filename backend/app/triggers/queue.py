"""Task queue seam for trigger processing (FR-M2-05..07; Arq adapter per ADR 0005).

Persistence is NOT the queue's job: a trigger row exists (status received/queued) before it is
enqueued, and ``Dispatcher.recover`` re-enqueues unfinished rows after a crash, so delivery is
at-least-once and the handler is idempotent.
"""

from __future__ import annotations

import asyncio
import contextlib
import heapq
import itertools
import uuid
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from app.core.interfaces import Clock


@dataclass(frozen=True)
class TriggerJob:
    tenant_id: uuid.UUID
    trigger_id: uuid.UUID

    def key(self) -> str:
        return f"{self.tenant_id}:{self.trigger_id}"


@runtime_checkable
class TaskQueue(Protocol):
    async def enqueue(self, job: TriggerJob, *, delay: float = 0.0) -> None: ...

    async def dequeue(self, *, timeout: float = 1.0) -> TriggerJob | None: ...


class InMemoryQueue:
    """Single-process queue honouring delays against the injected clock."""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._heap: list[tuple[float, int, TriggerJob]] = []
        self._seq = itertools.count()
        self._wakeup = asyncio.Event()

    def __len__(self) -> int:
        return len(self._heap)

    async def enqueue(self, job: TriggerJob, *, delay: float = 0.0) -> None:
        ready = self._clock.now().timestamp() + max(0.0, delay)
        heapq.heappush(self._heap, (ready, next(self._seq), job))
        self._wakeup.set()

    async def dequeue(self, *, timeout: float = 1.0) -> TriggerJob | None:
        deadline = asyncio.get_running_loop().time() + timeout
        while True:
            now = self._clock.now().timestamp()
            if self._heap and self._heap[0][0] <= now:
                return heapq.heappop(self._heap)[2]
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return None
            self._wakeup.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wakeup.wait(), timeout=min(remaining, 0.05))

    def drain(self) -> list[TriggerJob]:
        """Test helper: pop everything that is ready now, in order."""
        now = self._clock.now().timestamp()
        out: list[TriggerJob] = []
        while self._heap and self._heap[0][0] <= now:
            out.append(heapq.heappop(self._heap)[2])
        return out


class ArqQueue:
    """Adapter over an ``arq`` Redis pool. The worker side calls ``Dispatcher.handle`` (see
    ``arq_process_trigger``); ``dequeue`` is not used because Arq pushes jobs to workers."""

    JOB_NAME = "process_trigger"

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def enqueue(self, job: TriggerJob, *, delay: float = 0.0) -> None:
        await self._pool.enqueue_job(
            self.JOB_NAME, str(job.tenant_id), str(job.trigger_id),
            _job_id=job.key(),  # Arq ignores a duplicate enqueue of the same id
            _defer_by=delay if delay > 0 else None,
        )  # fmt: skip

    async def dequeue(self, *, timeout: float = 1.0) -> TriggerJob | None:
        raise NotImplementedError("Arq pushes jobs to workers; use arq_process_trigger")


async def arq_process_trigger(ctx: dict[str, Any], tenant_id: str, trigger_id: str) -> str:
    """Arq worker entry point. ``ctx['dispatcher']`` is created in the worker's on_startup."""
    result = await ctx["dispatcher"].handle(TriggerJob(uuid.UUID(tenant_id), uuid.UUID(trigger_id)))
    return str(result.outcome)
