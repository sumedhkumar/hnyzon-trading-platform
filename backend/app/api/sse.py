"""Server-Sent Events helper with heartbeat and clean cancellation (FR-M10-05)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi.responses import StreamingResponse


def format_sse(data: Any, *, event: str | None = None, id: str | None = None) -> str:
    lines = []
    if id is not None:
        lines.append(f"id: {id}")
    if event is not None:
        lines.append(f"event: {event}")
    payload = data if isinstance(data, str) else json.dumps(data, default=str)
    lines.extend(f"data: {line}" for line in payload.splitlines() or [""])
    return "\n".join(lines) + "\n\n"


async def with_heartbeat(
    source: AsyncIterator[tuple[Any, ...]], heartbeat: float
) -> AsyncIterator[str]:
    """``source`` yields (event, data) or (event, data, id); ``id`` becomes the SSE ``id:`` line."""
    pending: asyncio.Task[tuple[Any, ...]] | None = None
    try:
        while True:
            if pending is None:
                pending = asyncio.ensure_future(source.__anext__())
            done, _ = await asyncio.wait({pending}, timeout=heartbeat)
            if not done:
                yield ": heartbeat\n\n"
                continue
            try:
                item = pending.result()
            except StopAsyncIteration:
                pending = None
                return
            pending = None
            yield format_sse(item[1], event=item[0], id=item[2] if len(item) > 2 else None)
    finally:
        if pending is not None:
            pending.cancel()
            # let the cancelled __anext__ finish unwinding before closing the generator
            await asyncio.gather(pending, return_exceptions=True)
        aclose = getattr(source, "aclose", None)
        if aclose is not None:
            await aclose()


def sse_response(
    source: AsyncIterator[tuple[Any, ...]], *, heartbeat: float = 15.0
) -> StreamingResponse:
    """``source`` yields (event_name, data). Idle streams emit ``: heartbeat`` comments."""
    return StreamingResponse(
        with_heartbeat(source, heartbeat),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
