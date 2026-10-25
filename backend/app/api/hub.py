"""In-process event hub behind the dashboard's live views (FR-M10-05).

The pipeline, executor hooks and supervisors ``publish`` small JSON-able events; SSE clients ``subscribe`` and receive them. Each
subscriber has a bounded queue and a slow or dead client simply loses the oldest events - it can never slow down a trading path.
Events are tenant-scoped; a short replay buffer lets a page that just opened show what happened a moment ago (and ``Last-Event-ID``
resume work for brief disconnects). With several API workers, pair this with the Redis bus (ADR 0005); the single-worker default
needs nothing else.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import uuid
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

BUFFER = 200
QUEUE = 100


@dataclass(frozen=True)
class HubEvent:
    id: int
    tenant_id: uuid.UUID
    kind: str  # progress | decision | order | kill_switch | service | job | notification
    data: dict[str, Any]


@dataclass(eq=False)
class _Subscriber:
    tenant_id: uuid.UUID
    queue: asyncio.Queue[HubEvent] = field(default_factory=lambda: asyncio.Queue(QUEUE))
    kinds: frozenset[str] | None = None


class EventHub:
    def __init__(self) -> None:
        self._subs: set[_Subscriber] = set()
        self._recent: deque[HubEvent] = deque(maxlen=BUFFER)
        self._counter = itertools.count(1)

    def publish(self, tenant_id: uuid.UUID, kind: str, data: dict[str, Any]) -> HubEvent:
        event = HubEvent(next(self._counter), tenant_id, kind, data)
        self._recent.append(event)
        for sub in list(self._subs):
            if sub.tenant_id != tenant_id or (sub.kinds is not None and kind not in sub.kinds):
                continue
            if sub.queue.full():  # drop the oldest rather than block the publisher
                with contextlib.suppress(asyncio.QueueEmpty):
                    sub.queue.get_nowait()
            sub.queue.put_nowait(event)
        return event

    def recent(
        self, tenant_id: uuid.UUID, *, after: int = 0, kinds: frozenset[str] | None = None
    ) -> list[HubEvent]:
        return [
            e
            for e in self._recent
            if e.tenant_id == tenant_id and e.id > after and (kinds is None or e.kind in kinds)
        ]

    async def subscribe(
        self,
        tenant_id: uuid.UUID,
        *,
        after: int = 0,
        kinds: frozenset[str] | None = None,
        backlog: bool = True,
    ) -> AsyncIterator[tuple[str, dict[str, Any], str]]:
        """Yield ``(kind, data, id)`` tuples (the shape ``sse_response`` expects)."""
        sub = _Subscriber(tenant_id, kinds=kinds)
        self._subs.add(sub)
        last = after
        try:
            if backlog:
                for event in self.recent(tenant_id, after=after, kinds=kinds):
                    last = max(last, event.id)
                    yield event.kind, event.data, str(event.id)
            while True:
                event = await sub.queue.get()
                if (
                    event.id > last
                ):  # an event published while the backlog was being built shows up in both places
                    last = event.id
                    yield event.kind, event.data, str(event.id)
        finally:
            self._subs.discard(sub)

    @property
    def subscribers(self) -> int:
        return len(self._subs)
