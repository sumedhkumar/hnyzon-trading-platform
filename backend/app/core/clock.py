"""Injectable time and ids. Never call datetime.now()/uuid4() in domain code."""

from __future__ import annotations

import os
import time
import uuid
from datetime import UTC, datetime, timedelta


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class FakeClock:
    """Deterministic, manually advanced clock for tests and replay (FR-M9-01)."""

    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
        if self._now.tzinfo is None:
            raise ValueError("FakeClock start must be timezone-aware")

    def now(self) -> datetime:
        return self._now

    def advance(self, **kwargs: float) -> datetime:
        self._now += timedelta(**kwargs)
        return self._now

    def set(self, value: datetime) -> None:
        if value.tzinfo is None:
            raise ValueError("timezone-aware datetime required")
        self._now = value


def uuid7() -> uuid.UUID:
    """Time-ordered UUID (RFC 9562 v7); Python 3.12 has no stdlib uuid7."""
    ms = time.time_ns() // 1_000_000
    rand = int.from_bytes(os.urandom(10), "big")
    value = (ms & ((1 << 48) - 1)) << 80
    value |= 0x7 << 76
    value |= ((rand >> 68) & 0xFFF) << 64
    value |= 0b10 << 62
    value |= rand & ((1 << 62) - 1)
    return uuid.UUID(int=value)


class UuidGenerator:
    def new_id(self) -> uuid.UUID:
        return uuid7()


class SequentialIdGenerator:
    """Deterministic ids for tests: 00000000-0000-0000-0000-000000000001, ..."""

    def __init__(self, start: int = 1) -> None:
        self._n = start

    def new_id(self) -> uuid.UUID:
        value = uuid.UUID(int=self._n)
        self._n += 1
        return value
