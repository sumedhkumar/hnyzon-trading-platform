"""Hard timeouts and jittered retries around any ``LLMProvider`` (FR-M3-01, FR-M3-03).

* The timeout is per tier (fast 90 s, deep 240 s by default) and is enforced HERE, so every provider - including a fake
  that hangs - obeys it.
* Retries (default 2) are for transient errors only (timeout, connection, 5xx, 429). Auth errors, bad requests and
  refusals are never retried: a retry cannot change the answer and may repeat a cost.
* Outbound text goes through ``redact`` before it leaves the process.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable

from app.core.interfaces import LLMProvider
from app.core.logging import get_logger
from app.core.models.ops import LLMRequest, LLMResponse
from app.llm.errors import LLMError, LLMTimeout
from app.llm.redact import redact

log = get_logger(__name__)
Sleep = Callable[[float], Awaitable[None]]


class ResilientLLM:
    name = "resilient"

    def __init__(
        self,
        inner: LLMProvider,
        *,
        timeout_fast: float = 90.0,
        timeout_deep: float = 240.0,
        max_retries: int = 2,
        base_delay: float = 0.5,
        sleep: Sleep = asyncio.sleep,
        rng: random.Random | None = None,
        redact_outbound: bool = True,
    ) -> None:
        self._inner = inner
        self._timeouts = {"fast": timeout_fast, "deep": timeout_deep}
        self._retries, self._base, self._sleep = max_retries, base_delay, sleep
        self._rng = rng or random.Random()  # noqa: S311 - jitter, not security
        self._redact = redact_outbound
        self.name = f"resilient({getattr(inner, 'name', 'llm')})"

    def _prepare(self, request: LLMRequest) -> LLMRequest:
        if not self._redact:
            return request
        return request.model_copy(
            update={"system": redact(request.system), "prompt": redact(request.prompt)}
        )

    async def complete(self, request: LLMRequest) -> LLMResponse:
        request = self._prepare(request)
        timeout = self._timeouts[request.tier]
        attempt = 0
        while True:
            try:
                async with asyncio.timeout(timeout):
                    return await self._inner.complete(request)
            except TimeoutError:
                error: LLMError = LLMTimeout(f"{request.tier} LLM call exceeded {timeout:g}s")
            except LLMError as exc:
                error = exc
            if not error.retryable or attempt >= self._retries:
                raise error
            attempt += 1
            delay = (
                self._base * (2 ** (attempt - 1)) * (0.5 + self._rng.random())
            )  # exponential + jitter
            log.warning(
                "llm_retry",
                attempt=attempt,
                error=error.code,
                delay=round(delay, 3),
                tier=request.tier,
            )
            await self._sleep(delay)
