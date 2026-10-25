"""Background worker placeholder (Module 2 adds the trigger queue consumers, Arq jobs).

For now it only proves the process model: starts, logs a heartbeat, stops cleanly on SIGTERM.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from pathlib import Path

from app.core.config import load_settings
from app.core.logging import configure_logging, get_logger

ALIVE_FILE = Path("/tmp/worker.alive")  # noqa: S108 - container-local liveness marker


async def run(
    interval: float = 30.0,
    *,
    stop: asyncio.Event | None = None,
    alive_file: Path = ALIVE_FILE,
) -> None:
    settings = load_settings()
    configure_logging(settings.log_level)
    log = get_logger("worker")
    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):  # not supported on Windows loops
            loop.add_signal_handler(sig, stop.set)
    log.info("worker_started", environment=settings.environment.value)
    await asyncio.to_thread(alive_file.touch)
    while not stop.is_set():
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval)
        if not stop.is_set():
            await asyncio.to_thread(alive_file.touch)
            log.info("worker_heartbeat")
    log.info("worker_stopped")


if __name__ == "__main__":
    asyncio.run(run())
