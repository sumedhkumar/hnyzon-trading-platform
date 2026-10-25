"""Supervisor (FR-M12-05): keep long-running components alive, restart them with a cooldown, and always say what state they are in.

Every component has one of five NAMED states - there is no "loading..." that can hang silently:

``starting`` -> ``running`` -> (crash) -> ``restarting`` (with the next attempt time) -> ``running`` ... -> ``failed`` once it crashed
``max_restarts`` times inside ``healthy_after`` seconds; ``stopped`` after a clean shutdown. A component that stays up for
``healthy_after`` seconds gets its crash budget back. State changes are reported to ``on_change`` (notifications, metrics) and
``status()`` is what the dashboard and the status endpoint show. Only the exception CLASS is kept as the error (messages can carry
secrets). Time and sleeping are injected so tests run instantly.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from app.core.interfaces import Clock
from app.core.logging import get_logger

log = get_logger(__name__)


class ServiceState(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    RESTARTING = "restarting"
    FAILED = "failed"
    STOPPED = "stopped"


@dataclass(frozen=True)
class ServiceStatus:
    name: str
    state: ServiceState
    since: datetime
    restarts: int = 0
    last_error: str | None = None
    next_attempt_at: datetime | None = None
    critical: bool = False

    @property
    def healthy(self) -> bool:
        return self.state is ServiceState.RUNNING

    def describe(self) -> str:
        if self.state is ServiceState.RESTARTING and self.next_attempt_at:
            return f"{self.name}: restarting after {self.last_error} (attempt at {self.next_attempt_at.isoformat()})"
        if self.state is ServiceState.FAILED:
            return f"{self.name}: FAILED after {self.restarts} restarts ({self.last_error}); needs attention"
        return f"{self.name}: {self.state.value}"


Factory = Callable[[asyncio.Event], Awaitable[None]]
OnChange = Callable[[ServiceStatus], Awaitable[None]]


@dataclass
class _Service:
    name: str
    factory: Factory
    critical: bool
    status: ServiceStatus
    task: asyncio.Task[None] | None = None
    crashes: list[datetime] = field(default_factory=list)


class Supervisor:
    def __init__(
        self,
        clock: Clock,
        *,
        on_change: OnChange | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        base_cooldown: float = 2.0,
        max_cooldown: float = 60.0,
        max_restarts: int = 5,
        healthy_after: float = 120.0,
    ) -> None:
        self._clock, self._on_change, self._sleep = clock, on_change, sleep
        self._base, self._max_cooldown = base_cooldown, max_cooldown
        self._max_restarts, self._healthy = max_restarts, healthy_after
        self._services: dict[str, _Service] = {}
        self._stop = asyncio.Event()

    def add(self, name: str, factory: Factory, *, critical: bool = False) -> None:
        if name in self._services:
            raise ValueError(f"service {name!r} already registered")
        status = ServiceStatus(name, ServiceState.STOPPED, self._clock.now(), critical=critical)
        self._services[name] = _Service(name, factory, critical, status)

    def status(self) -> list[ServiceStatus]:
        return [s.status for s in self._services.values()]

    def get(self, name: str) -> ServiceStatus:
        return self._services[name].status

    @property
    def all_healthy(self) -> bool:
        return all(s.healthy for s in self.status())

    async def start(self) -> None:
        self._stop.clear()
        for service in self._services.values():
            service.task = asyncio.create_task(self._run(service), name=f"svc:{service.name}")
        await asyncio.sleep(0)  # let each task publish its STARTING state

    async def stop(self) -> None:
        self._stop.set()
        for service in self._services.values():
            if service.task is not None:
                service.task.cancel()
        for service in self._services.values():
            if service.task is not None:
                with contextlib.suppress(asyncio.CancelledError):
                    await service.task
                service.task = None
            await self._set(service, ServiceState.STOPPED, next_attempt_at=None)

    async def _set(self, service: _Service, state: ServiceState, **changes: Any) -> None:
        old = service.status
        service.status = replace(
            old,
            state=state,
            since=self._clock.now() if state is not old.state else old.since,
            **changes,
        )
        if state is not old.state and self._on_change is not None:
            try:
                await self._on_change(service.status)
            except Exception:
                log.error("supervisor_callback_failed", service=service.name)

    async def _run(self, service: _Service) -> None:
        while not self._stop.is_set():
            await self._set(service, ServiceState.STARTING, next_attempt_at=None)
            started = self._clock.now()
            try:
                await self._set(service, ServiceState.RUNNING)
                await service.factory(self._stop)
                error = "exited unexpectedly" if not self._stop.is_set() else None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                error = type(exc).__name__
                log.error("service_crashed", service=service.name, exc_type=error)
            if self._stop.is_set():
                return
            now = self._clock.now()
            if now - started >= timedelta(seconds=self._healthy):
                service.crashes.clear()  # it was healthy for a while: fresh crash budget
            service.crashes.append(now)
            if len(service.crashes) > self._max_restarts:
                await self._set(
                    service,
                    ServiceState.FAILED,
                    restarts=service.status.restarts,
                    last_error=error,
                    next_attempt_at=None,
                )
                return
            cooldown = min(self._base * 2 ** (len(service.crashes) - 1), self._max_cooldown)
            await self._set(
                service,
                ServiceState.RESTARTING,
                restarts=service.status.restarts + 1,
                last_error=error,
                next_attempt_at=now + timedelta(seconds=cooldown),
            )
            await self._sleep(cooldown)
