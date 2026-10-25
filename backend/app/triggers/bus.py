"""Status-change fan-out for the trigger inbox and its SSE stream (FR-M2-09).

The append-only ``trigger_status_history`` table is the source of truth. The bus only delivers
live notifications; a slow subscriber is DISCONNECTED (flagged ``overflowed``) rather than silently
losing events, and resumes from history using the ``cursor`` of the last event it saw.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class StatusEvent:
    tenant_id: uuid.UUID
    trigger_id: uuid.UUID
    history_id: uuid.UUID
    seq: int
    from_status: str | None
    to_status: str
    reason: str | None
    ts: datetime
    instrument: str
    strategy_id: uuid.UUID

    @property
    def cursor(self) -> str:
        """Totally ordered resume token: microsecond timestamp then history id."""
        return f"{int(self.ts.timestamp() * 1_000_000):020d}-{self.history_id}"

    def to_json(self) -> str:
        data = asdict(self)
        data.update(
            tenant_id=str(self.tenant_id), trigger_id=str(self.trigger_id),
            history_id=str(self.history_id), strategy_id=str(self.strategy_id),
            ts=self.ts.isoformat(),
        )  # fmt: skip
        return json.dumps(data)

    @classmethod
    def from_json(cls, text: str) -> StatusEvent:
        d: dict[str, Any] = json.loads(text)
        return cls(
            tenant_id=uuid.UUID(d["tenant_id"]), trigger_id=uuid.UUID(d["trigger_id"]),
            history_id=uuid.UUID(d["history_id"]), seq=int(d["seq"]), from_status=d["from_status"],
            to_status=d["to_status"], reason=d["reason"],
            ts=datetime.fromisoformat(d["ts"]).astimezone(UTC), instrument=d["instrument"],
            strategy_id=uuid.UUID(d["strategy_id"]),
        )  # fmt: skip


def parse_cursor(cursor: str) -> tuple[datetime, uuid.UUID] | None:
    """Inverse of ``StatusEvent.cursor``; None for anything malformed (resume from 'now')."""
    try:
        micros, _, hid = cursor.partition("-")
        return datetime.fromtimestamp(int(micros) / 1_000_000, UTC), uuid.UUID(hid)
    except (ValueError, OverflowError):
        return None


class Subscription:
    def __init__(self, queue: asyncio.Queue[StatusEvent]) -> None:
        self._q = queue
        self.overflowed = False

    async def events(self) -> AsyncIterator[StatusEvent]:
        while not self.overflowed:
            yield await self._q.get()


@runtime_checkable
class EventBus(Protocol):
    async def publish(self, event: StatusEvent) -> None: ...

    def subscribe(self, tenant_id: uuid.UUID) -> Any:
        """Async context manager yielding a ``Subscription``-like object with ``events()``."""
        ...


class InMemoryBus:
    def __init__(self, max_queue: int = 1000) -> None:
        self._subs: dict[uuid.UUID, list[tuple[asyncio.Queue[StatusEvent], Subscription]]] = {}
        self._max = max_queue

    async def publish(self, event: StatusEvent) -> None:
        for q, sub in list(self._subs.get(event.tenant_id, [])):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                sub.overflowed = True  # disconnect: the client resumes from history

    @asynccontextmanager
    async def subscribe(self, tenant_id: uuid.UUID) -> AsyncIterator[Subscription]:
        q: asyncio.Queue[StatusEvent] = asyncio.Queue(maxsize=self._max)
        sub = Subscription(q)
        self._subs.setdefault(tenant_id, []).append((q, sub))
        try:
            yield sub
        finally:
            self._subs[tenant_id] = [
                (a, b) for a, b in self._subs.get(tenant_id, []) if b is not sub
            ]


class RedisBus:
    """Redis pub/sub so every API worker sees every status change."""

    def __init__(self, client: Any, *, prefix: str = "hnyzon:") -> None:
        self._r = client
        self._p = prefix

    def _channel(self, tenant_id: uuid.UUID) -> str:
        return f"{self._p}triggers:{tenant_id}"

    async def publish(self, event: StatusEvent) -> None:
        await self._r.publish(self._channel(event.tenant_id), event.to_json())

    @asynccontextmanager
    async def subscribe(self, tenant_id: uuid.UUID) -> AsyncIterator[_RedisSubscription]:
        pubsub = self._r.pubsub()
        await pubsub.subscribe(self._channel(tenant_id))
        try:
            yield _RedisSubscription(pubsub)
        finally:
            await pubsub.unsubscribe()
            await pubsub.aclose()


class _RedisSubscription:
    overflowed = False

    def __init__(self, pubsub: Any) -> None:
        self._ps = pubsub

    async def events(self) -> AsyncIterator[StatusEvent]:
        while True:
            message = await self._ps.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if message is None:
                await asyncio.sleep(0)
                continue
            yield StatusEvent.from_json(message["data"])
