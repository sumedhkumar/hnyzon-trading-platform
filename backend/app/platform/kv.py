"""Small key-value store abstraction for rate limits, dedupe locks, leases and nonces (ADR 0005).

Two implementations behind one Protocol: ``InMemoryKV`` (single process; Clock-driven so tests and
the SQLite self-host edition work) and ``RedisKV`` (shared across API workers). Semantics are
identical and verified by one conformance suite run against both.
"""

from __future__ import annotations

import asyncio
from typing import Any, Protocol, runtime_checkable

from app.core.interfaces import Clock

_INCR_LUA = """
local v = redis.call('INCR', KEYS[1])
if v == 1 then redis.call('PEXPIRE', KEYS[1], ARGV[1]) end
return v
"""
_REFRESH_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
return 0
"""
_RELEASE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


@runtime_checkable
class KeyValueStore(Protocol):
    async def incr(self, key: str, *, ttl: float) -> int:
        """Atomically add 1; the TTL is applied when the key is created. Returns the new value."""
        ...

    async def set_if_absent(self, key: str, value: str, *, ttl: float) -> bool: ...

    async def get(self, key: str) -> str | None: ...

    async def delete(self, key: str) -> None: ...

    async def ttl(self, key: str) -> float | None:
        """Remaining lifetime in seconds, or None when the key does not exist."""
        ...

    async def refresh_if_owner(self, key: str, value: str, *, ttl: float) -> bool:
        """Extend a lease only if it is still held by ``value`` (compare-and-expire)."""
        ...

    async def release_if_owner(self, key: str, value: str) -> bool:
        """Delete a lease only if it is still held by ``value`` (compare-and-delete)."""
        ...


class InMemoryKV:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._data: dict[str, tuple[str, float]] = {}
        self._lock = asyncio.Lock()

    def _now(self) -> float:
        return self._clock.now().timestamp()

    def _live(self, key: str) -> tuple[str, float] | None:
        item = self._data.get(key)
        if item is None:
            return None
        if item[1] <= self._now():
            del self._data[key]
            return None
        return item

    async def incr(self, key: str, *, ttl: float) -> int:
        async with self._lock:
            item = self._live(key)
            if item is None:
                self._data[key] = ("1", self._now() + ttl)
                return 1
            value = int(item[0]) + 1
            self._data[key] = (str(value), item[1])
            return value

    async def set_if_absent(self, key: str, value: str, *, ttl: float) -> bool:
        async with self._lock:
            if self._live(key) is not None:
                return False
            self._data[key] = (value, self._now() + ttl)
            return True

    async def get(self, key: str) -> str | None:
        async with self._lock:
            item = self._live(key)
            return None if item is None else item[0]

    async def delete(self, key: str) -> None:
        async with self._lock:
            self._data.pop(key, None)

    async def ttl(self, key: str) -> float | None:
        async with self._lock:
            item = self._live(key)
            return None if item is None else item[1] - self._now()

    async def refresh_if_owner(self, key: str, value: str, *, ttl: float) -> bool:
        async with self._lock:
            item = self._live(key)
            if item is None or item[0] != value:
                return False
            self._data[key] = (value, self._now() + ttl)
            return True

    async def release_if_owner(self, key: str, value: str) -> bool:
        async with self._lock:
            item = self._live(key)
            if item is None or item[0] != value:
                return False
            del self._data[key]
            return True


class RedisKV:
    """Redis-backed store. ``client`` is a ``redis.asyncio.Redis`` (decode_responses=True)."""

    def __init__(self, client: Any, *, prefix: str = "hnyzon:") -> None:
        self._r = client
        self._p = prefix

    def _k(self, key: str) -> str:
        return self._p + key

    async def incr(self, key: str, *, ttl: float) -> int:
        return int(await self._r.eval(_INCR_LUA, 1, self._k(key), int(ttl * 1000)))

    async def set_if_absent(self, key: str, value: str, *, ttl: float) -> bool:
        return bool(await self._r.set(self._k(key), value, nx=True, px=int(ttl * 1000)))

    async def get(self, key: str) -> str | None:
        value = await self._r.get(self._k(key))
        return None if value is None else str(value)

    async def delete(self, key: str) -> None:
        await self._r.delete(self._k(key))

    async def ttl(self, key: str) -> float | None:
        ms = int(await self._r.pttl(self._k(key)))
        return None if ms < 0 else ms / 1000

    async def refresh_if_owner(self, key: str, value: str, *, ttl: float) -> bool:
        return bool(await self._r.eval(_REFRESH_LUA, 1, self._k(key), value, int(ttl * 1000)))

    async def release_if_owner(self, key: str, value: str) -> bool:
        return bool(await self._r.eval(_RELEASE_LUA, 1, self._k(key), value))
