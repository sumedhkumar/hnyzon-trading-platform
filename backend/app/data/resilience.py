"""TTL cache + stale-on-error + backoff + circuit breaker for every external call (FR-M1-09).

Patterns studied (re-implemented, not copied):
reference-repos/QuantDinger/backend_api_python/app/data_sources/{cache_manager,circuit_breaker}.py.

All time comes from the injectable ``Clock`` so behaviour is deterministic in tests and replay.
"""

from __future__ import annotations

import asyncio
import random
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TypeVar

import httpx

from app.core.interfaces import Clock
from app.data.errors import CircuitOpenError, ProviderHTTPError, ProviderUnavailableError

T = TypeVar("T")

Observer = Callable[[str, str], None]  # (source, event) -> None; events: see ResilientCall


@dataclass(frozen=True)
class Fetched[T]:
    """A value plus how trustworthy it is. ``stale`` data must be labelled downstream."""

    value: T
    stale: bool
    age_seconds: float
    source: str
    error: str | None = None  # class name of the failure that forced a stale answer


class TtlCache[T]:
    def __init__(self, clock: Clock, default_ttl: float = 30.0, max_entries: int = 1024) -> None:
        self._clock = clock
        self._ttl = default_ttl
        self._max = max_entries
        self._data: OrderedDict[str, tuple[T, float, float]] = OrderedDict()

    def set(self, key: str, value: T, ttl: float | None = None) -> None:
        self._data[key] = (
            value,
            self._clock.now().timestamp(),
            ttl if ttl is not None else self._ttl,
        )
        self._data.move_to_end(key)
        while len(self._data) > self._max:
            self._data.popitem(last=False)

    def get(self, key: str) -> tuple[T, float, bool] | None:
        """Return (value, age_seconds, fresh) or None. Expired entries are kept for stale reads."""
        item = self._data.get(key)
        if item is None:
            return None
        value, stored_at, ttl = item
        age = self._clock.now().timestamp() - stored_at
        return value, age, age <= ttl

    def __len__(self) -> int:
        return len(self._data)


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    """closed --N failures--> open --cooldown--> half_open --success--> closed / --failure--> open."""

    def __init__(
        self,
        clock: Clock,
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
        half_open_max_calls: int = 1,
    ) -> None:
        self._clock = clock
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self.half_open_max_calls = half_open_max_calls
        self._failures = 0
        self._opened_at: float | None = None
        self._half_open_calls = 0

    @property
    def state(self) -> BreakerState:
        if self._opened_at is None:
            return BreakerState.CLOSED
        elapsed = self._clock.now().timestamp() - self._opened_at
        return BreakerState.HALF_OPEN if elapsed >= self.cooldown_seconds else BreakerState.OPEN

    def allow(self) -> bool:
        state = self.state
        if state is BreakerState.CLOSED:
            return True
        if state is BreakerState.HALF_OPEN and self._half_open_calls < self.half_open_max_calls:
            self._half_open_calls += 1
            return True
        return False

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None
        self._half_open_calls = 0

    def record_failure(self) -> None:
        self._failures += 1
        if self.state is BreakerState.HALF_OPEN or self._failures >= self.failure_threshold:
            self._opened_at = self._clock.now().timestamp()
            self._half_open_calls = 0


def backoff_delay(
    attempt: int,
    base: float = 0.2,
    cap: float = 5.0,
    jitter: float = 0.5,
    rng: Callable[[], float] = random.random,
) -> float:
    """Exponential backoff with proportional jitter: attempt 0 -> ~base, doubling up to ``cap``."""
    raw = min(cap, base * (2**attempt))
    return float(raw * (1 - jitter + jitter * rng()))


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, ProviderHTTPError):
        return exc.retryable
    return isinstance(
        exc,
        httpx.TransportError | httpx.TimeoutException | TimeoutError | ConnectionError | OSError,
    )


class ResilientCall:
    """One instance per upstream (provider/feed). ``call`` is the only way to hit the network.

    Order: fresh cache -> breaker gate -> fetch with retries/backoff -> on total failure serve a
    stale cached value (labelled ``stale=True``) or raise ProviderUnavailableError.
    Observer events: hit, miss, retry, failure, stale_served, breaker_open.
    """

    def __init__(
        self,
        name: str,
        clock: Clock,
        *,
        cache: TtlCache[object] | None = None,
        breaker: CircuitBreaker | None = None,
        retries: int = 2,
        base_delay: float = 0.2,
        max_delay: float = 5.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: Callable[[], float] = random.random,
        observer: Observer | None = None,
    ) -> None:
        self.name = name
        self._clock = clock
        self.cache: TtlCache[object] = cache or TtlCache(clock)
        self.breaker = breaker or CircuitBreaker(clock)
        self._retries = retries
        self._base = base_delay
        self._max = max_delay
        self._sleep = sleep
        self._rng = rng
        self._observer = observer

    def _emit(self, event: str) -> None:
        if self._observer is not None:
            self._observer(self.name, event)

    async def call(
        self, key: str, fetch: Callable[[], Awaitable[T]], *, ttl: float | None = None
    ) -> Fetched[T]:
        cached = self.cache.get(key)
        if cached is not None and cached[2]:
            self._emit("hit")
            return Fetched(cached[0], False, cached[1], self.name)  # type: ignore[arg-type]
        self._emit("miss")

        last_exc: BaseException | None = None
        if self.breaker.allow():
            for attempt in range(self._retries + 1):
                try:
                    value = await fetch()
                except Exception as exc:
                    last_exc = exc
                    if not is_retryable(exc) or attempt == self._retries:
                        break
                    self._emit("retry")
                    await self._sleep(backoff_delay(attempt, self._base, self._max, rng=self._rng))
                else:
                    self.breaker.record_success()
                    self.cache.set(key, value, ttl)
                    return Fetched(value, False, 0.0, self.name)
            self.breaker.record_failure()
            self._emit("failure")
        else:
            self._emit("breaker_open")
            last_exc = CircuitOpenError(f"{self.name}: circuit open", missing_input=self.name)

        if cached is not None:  # stale-on-error
            self._emit("stale_served")
            return Fetched(
                cached[0],  # type: ignore[arg-type]
                True,
                cached[1],
                self.name,
                error=type(last_exc).__name__ if last_exc else None,
            )
        if isinstance(last_exc, CircuitOpenError):
            raise last_exc
        raise ProviderUnavailableError(
            f"{self.name}: unavailable and nothing cached ({type(last_exc).__name__})",
            missing_input=self.name,
        ) from last_exc
