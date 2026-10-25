"""LLM response cache for replay (FR-M9-02).

A replay that re-asks a live model every time is neither reproducible nor cheap. ``CachedLLM`` answers from a tenant-scoped
table keyed by (hash of the full request, model id) and calls the real provider only on a miss. Every answer it serves from
the table is marked ``cached=True``, which the pipeline turns into a visible "CACHED JUDGMENT" label on the decision: a replayed
answer is a recording of what the model said then, never a fresh opinion.

* Keys cover tier, system prompt, prompt, schema name/schema and image refs - any change to a prompt or a skill is a different key.
* ``strict`` mode (used to verify a replay is reproducible) refuses to call the model on a miss.
* The cache holds prompts, which contain tenant data, so rows are tenant-scoped (RLS) and never shared.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.interfaces import Clock, IdGenerator, LLMProvider
from app.core.models.ops import LLMRequest, LLMResponse
from app.llm.errors import LLMError
from app.platform.db.models import LlmCacheRow
from app.platform.db.session import Database


class CacheMissError(LLMError):
    """A strict replay needed an answer that was never recorded."""

    code = "llm_cache_miss"
    retryable = False


@dataclass
class CacheStats:
    hits: int = 0
    misses: int = 0


def prompt_hash(request: LLMRequest) -> str:
    material = json.dumps(
        {
            "tier": request.tier, "system": request.system, "prompt": request.prompt, "schema_name": request.json_schema_name,
            "schema": request.json_schema, "images": list(request.image_refs), "max_tokens": request.max_tokens,
        },
        ensure_ascii=False, sort_keys=True,
    )  # fmt: skip
    return hashlib.sha256(material.encode()).hexdigest()


class CachedLLM:
    name = "cached-llm"

    def __init__(
        self,
        inner: LLMProvider,
        db: Database,
        tenant_id: uuid.UUID,
        clock: Clock,
        ids: IdGenerator,
        *,
        model_ids: Mapping[str, str],
        strict: bool = False,
    ) -> None:
        """``model_ids`` maps a tier ('fast'/'deep') to the model id that tier resolves to (part of the cache key)."""
        self._inner, self._db, self._tenant, self._clock, self._ids = (
            inner,
            db,
            tenant_id,
            clock,
            ids,
        )
        self._models, self._strict = dict(model_ids), strict
        self.stats = CacheStats()

    def _model(self, request: LLMRequest) -> str:
        try:
            return self._models[request.tier]
        except KeyError:
            raise LLMError(f"no model id configured for tier {request.tier!r}") from None

    async def complete(self, request: LLMRequest) -> LLMResponse:
        key, model = prompt_hash(request), self._model(request)
        async with self._db.session(self._tenant) as s:
            row = (
                await s.execute(
                    select(LlmCacheRow).where(
                        LlmCacheRow.prompt_hash == key, LlmCacheRow.model_id == model
                    )
                )
            ).scalar_one_or_none()
        if row is not None:
            self.stats.hits += 1
            # a cached answer costs nothing NOW; the original cost is in the llm_usage of the run that recorded it
            return LLMResponse.model_validate(row.response).model_copy(
                update={"cached": True, "cost_usd": Decimal(0)}
            )
        if self._strict:
            raise CacheMissError(
                "strict replay: this request was never recorded (re-run non-strict to record it)"
            )
        self.stats.misses += 1
        response = await self._inner.complete(request)
        stored = response.model_copy(update={"cached": False, "cost_usd": None})
        try:
            async with self._db.session(self._tenant) as s:
                s.add(
                    LlmCacheRow(
                        id=self._ids.new_id(), tenant_id=self._tenant, prompt_hash=key, model_id=model,
                        response=stored.model_dump(mode="json"), created_at=self._clock.now(),
                    )
                )  # fmt: skip
        except (
            IntegrityError
        ):  # a concurrent identical call recorded it first: keep the earlier answer
            pass
        return response
