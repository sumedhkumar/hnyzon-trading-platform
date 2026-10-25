"""Sliding-window rate limiter on the key-value store (FR-M2-02).

Uses the two-bucket "sliding window counter" estimate: requests in the current window plus the
previous window weighted by how much of it still overlaps. Cheap (two keys), no hot-key lists, and
shared across API workers when the store is Redis. A denial carries the reason and a retry hint so
the caller can tell the user exactly what happened (never a silent drop).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from app.core.interfaces import Clock
from app.platform.kv import KeyValueStore


@dataclass(frozen=True)
class RateDecision:
    allowed: bool
    limit: int
    remaining: int
    retry_after: int  # seconds; 0 when allowed
    scope: str
    reason: str | None = None


class RateLimiter:
    def __init__(self, kv: KeyValueStore, clock: Clock, *, window_seconds: int = 60) -> None:
        self._kv = kv
        self._clock = clock
        self._w = window_seconds

    async def check(self, scope: str, ident: str, limit: int) -> RateDecision:
        now = self._clock.now().timestamp()
        window = int(now // self._w)
        elapsed = now - window * self._w
        cur = await self._kv.incr(f"rl:{scope}:{ident}:{window}", ttl=self._w * 2)
        prev_raw = await self._kv.get(f"rl:{scope}:{ident}:{window - 1}")
        prev = int(prev_raw) if prev_raw is not None else 0
        estimated = prev * (1 - elapsed / self._w) + cur
        if estimated <= limit:
            return RateDecision(True, limit, max(0, math.floor(limit - estimated)), 0, scope)
        retry_after = max(1, math.ceil(self._w - elapsed))
        return RateDecision(
            False, limit, 0, retry_after, scope,
            f"{scope} rate limit of {limit} per {self._w}s exceeded; retry in {retry_after}s",
        )  # fmt: skip

    async def check_all(self, checks: Sequence[tuple[str, str, int]]) -> RateDecision:
        """Evaluate every (scope, ident, limit); returns the first denial, else the tightest allow."""
        decisions = [await self.check(scope, ident, limit) for scope, ident, limit in checks]
        denied = [d for d in decisions if not d.allowed]
        if denied:
            return max(denied, key=lambda d: d.retry_after)
        return min(decisions, key=lambda d: d.remaining)
