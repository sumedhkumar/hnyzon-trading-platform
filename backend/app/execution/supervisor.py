"""The execution supervisor: one loop that keeps the book honest (FR-M7-08..10).

Every ``interval`` seconds, for each tenant: reconcile venue state with the database, apply profile square-offs, then
manage open positions. Each step is isolated - a failure in one is logged, counted and alerted, and never stops the
others or the loop. Square-off runs BEFORE management so a position that must be flat is never re-protected instead.

The loop is a plain asyncio task so it is testable with an injected ``sleep``; scheduling across processes
(one supervisor per tenant shard) is the platform layer's job (Module 8).
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.core.logging import get_logger
from app.execution.position_manager import ManagementReport, PositionManager
from app.execution.reconciler import Reconciler, ReconcileReport
from app.execution.squareoff import SquareOffReport, SquareOffService

log = get_logger(__name__)
Sleep = Callable[[float], Awaitable[None]]
TenantSource = Callable[[], Awaitable[list[uuid.UUID]]]
Alert = Callable[[str], Awaitable[None]]


@dataclass
class TickReport:
    reconcile: dict[uuid.UUID, ReconcileReport] = field(default_factory=dict)
    square_off: dict[uuid.UUID, SquareOffReport] = field(default_factory=dict)
    management: dict[uuid.UUID, ManagementReport] = field(default_factory=dict)
    errors: list[tuple[str, uuid.UUID, str]] = field(
        default_factory=list
    )  # (step, tenant, exception type)

    @property
    def clean(self) -> bool:
        return (
            not self.errors
            and all(r.clean for r in self.reconcile.values())
            and all(r.clean for r in self.square_off.values())
            and not any(r.failed for r in self.management.values())
        )


class ExecutionSupervisor:
    def __init__(
        self,
        tenants: TenantSource,
        reconciler: Reconciler,
        square_off: SquareOffService,
        manager: PositionManager,
        *,
        interval_seconds: float = 30.0,
        sleep: Sleep = asyncio.sleep,
        alert: Alert | None = None,
    ) -> None:
        self._tenants, self._reconciler, self._square_off, self._manager = (
            tenants,
            reconciler,
            square_off,
            manager,
        )
        self._interval, self._sleep, self._alert = interval_seconds, sleep, alert
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self.ticks = 0

    async def tick(self) -> TickReport:
        report = TickReport()
        for tenant in await self._tenants():
            await self._step(
                "reconcile", tenant, self._reconciler.run_once, report.reconcile, report
            )
            await self._step(
                "square_off", tenant, self._square_off.run_once, report.square_off, report
            )
            await self._step(
                "management", tenant, self._manager.run_once, report.management, report
            )
        self.ticks += 1
        return report

    async def _step(
        self,
        name: str,
        tenant: uuid.UUID,
        fn: Callable[[uuid.UUID], Awaitable[object]],
        sink: dict[uuid.UUID, Any],
        report: TickReport,
    ) -> None:
        try:
            sink[tenant] = await fn(tenant)
        except Exception as exc:  # one broken step must not stop the others
            report.errors.append((name, tenant, type(exc).__name__))
            log.error(
                "execution_supervisor_step_failed",
                step=name,
                tenant=str(tenant),
                exc_type=type(exc).__name__,
            )
            if self._alert is not None:
                await self._alert(f"execution supervisor: {name} failed ({type(exc).__name__})")

    # ---- lifecycle ------------------------------------------------------------------------------
    async def run(self) -> None:
        while not self._stop.is_set():
            await self.tick()
            await self._sleep(self._interval)

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
