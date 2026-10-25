"""Per-call token and cost accounting (FR-M3-08), rolled up per run, tenant and day.

Every LLM call made through ``AccountingLLM`` is written to ``llm_usage``. A call to an unpriced model is stored with
``cost_usd = NULL`` and reported as *unpriced* in every rollup - it is never counted as free. A per-tenant daily hard
stop (``limit_usd``) makes the NEXT call fail with ``LLMBudgetExceeded`` so the orchestrator can degrade gracefully
(skip / rules-only) instead of silently overspending.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select

from app.core.interfaces import Clock, IdGenerator, LLMProvider
from app.core.models.ops import LLMRequest, LLMResponse
from app.llm.errors import LLMBudgetExceeded
from app.llm.pricing import PriceTable
from app.platform.db.models import LlmUsage
from app.platform.db.session import Database

ZERO = Decimal(0)


@dataclass
class RunStats:
    """Per-run call counters shared by every agent call of one pipeline run."""

    calls: int = 0
    cached_calls: int = 0


@dataclass(frozen=True)
class RunScope:
    tenant_id: uuid.UUID
    run_id: str
    decision_id: uuid.UUID | None = None
    stats: RunStats = field(default_factory=RunStats)


@dataclass(frozen=True)
class CostSummary:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    priced_cost_usd: Decimal = ZERO
    unpriced_calls: int = 0
    by_agent: dict[str, Decimal] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        """False when some calls had no known price: ``priced_cost_usd`` is then a lower bound."""
        return self.unpriced_calls == 0

    def render(self) -> str:
        suffix = "" if self.complete else f" + {self.unpriced_calls} unpriced call(s)"
        return f"{self.calls} calls, {self.input_tokens} in / {self.output_tokens} out, ${self.priced_cost_usd:.4f}{suffix}"


def summarize(rows: list[LlmUsage]) -> CostSummary:
    by_agent: dict[str, Decimal] = {}
    total = ZERO
    for r in rows:
        if r.cost_usd is not None:
            total += r.cost_usd
            by_agent[r.agent] = by_agent.get(r.agent, ZERO) + r.cost_usd
    return CostSummary(
        calls=len(rows), input_tokens=sum(r.input_tokens for r in rows), output_tokens=sum(r.output_tokens for r in rows),
        priced_cost_usd=total, unpriced_calls=sum(1 for r in rows if r.cost_usd is None), by_agent=by_agent,
    )  # fmt: skip


class UsageStore:
    def __init__(self, db: Database, clock: Clock, ids: IdGenerator) -> None:
        self._db, self._clock, self._ids = db, clock, ids

    async def record(
        self, scope: RunScope, agent: str, request: LLMRequest, response: LLMResponse
    ) -> None:
        async with self._db.session(scope.tenant_id) as s:
            s.add(
                LlmUsage(
                    id=self._ids.new_id(),
                    tenant_id=scope.tenant_id,
                    decision_id=scope.decision_id,
                    run_id=scope.run_id,
                    agent=agent[:32],
                    model_id=response.model_id[:100],
                    prompt_version=request.prompt_version,
                    input_tokens=response.input_tokens,
                    output_tokens=response.output_tokens,
                    cost_usd=response.cost_usd,
                    created_at=self._clock.now(),
                )
            )

    async def run_cost(self, tenant_id: uuid.UUID, run_id: str) -> CostSummary:
        async with self._db.session(tenant_id) as s:
            rows = (
                (await s.execute(select(LlmUsage).where(LlmUsage.run_id == run_id))).scalars().all()
            )
            return summarize(list(rows))

    async def day_cost(self, tenant_id: uuid.UUID, now: datetime | None = None) -> CostSummary:
        moment = now or self._clock.now()
        start = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        async with self._db.session(tenant_id) as s:
            rows = (
                (await s.execute(select(LlmUsage).where(LlmUsage.created_at >= start)))
                .scalars()
                .all()
            )
            return summarize(list(rows))


@dataclass(frozen=True)
class RunCost:
    run_id: str
    started: datetime
    summary: CostSummary


async def per_run_report(store: UsageStore, tenant_id: uuid.UUID, since: datetime) -> list[RunCost]:
    """Per-run totals since ``since`` (newest first): what each decision cost, with unpriced calls called out."""
    async with store._db.session(tenant_id) as s:
        rows = (
            (
                await s.execute(
                    select(LlmUsage).where(
                        LlmUsage.created_at >= since, LlmUsage.run_id.is_not(None)
                    )
                )
            )
            .scalars()
            .all()
        )
    runs: dict[str, list[LlmUsage]] = {}
    for r in rows:
        runs.setdefault(str(r.run_id), []).append(r)
    out = [RunCost(rid, min(r.created_at for r in rs), summarize(rs)) for rid, rs in runs.items()]
    return sorted(out, key=lambda r: r.started, reverse=True)


def render_report(runs: list[RunCost]) -> str:
    if not runs:
        return "no LLM usage in the period"
    total = sum((r.summary.priced_cost_usd for r in runs), ZERO)
    unpriced = sum(r.summary.unpriced_calls for r in runs)
    lines = [f"{r.started:%Y-%m-%d %H:%M} run {r.run_id[:12]}  {r.summary.render()}" for r in runs]
    suffix = f" + {unpriced} unpriced call(s)" if unpriced else ""
    lines.append(f"TOTAL {len(runs)} run(s): ${total:.4f}{suffix}")
    return "\n".join(lines)


class AccountingLLM:
    """Wraps a provider for ONE run/agent: prices the call if the provider did not, records it, enforces the day cap."""

    def __init__(
        self,
        inner: LLMProvider,
        store: UsageStore,
        prices: PriceTable,
        scope: RunScope,
        agent: str,
        *,
        limit_usd: Decimal | None = None,
    ) -> None:
        self._inner, self._store, self._prices = inner, store, prices
        self._scope, self._agent, self._limit = scope, agent, limit_usd
        self.name = f"accounting({getattr(inner, 'name', 'llm')})"

    async def complete(self, request: LLMRequest) -> LLMResponse:
        if self._limit is not None:
            spent = (await self._store.day_cost(self._scope.tenant_id)).priced_cost_usd
            if spent >= self._limit:
                raise LLMBudgetExceeded(
                    f"daily LLM budget reached (${spent:.2f} of ${self._limit:.2f})"
                )
        request = request.model_copy(update={"agent": request.agent or self._agent})
        response = await self._inner.complete(request)
        self._scope.stats.calls += 1
        self._scope.stats.cached_calls += 1 if response.cached else 0
        if response.cost_usd is None:
            cost = self._prices.cost(
                response.model_id, response.input_tokens, response.output_tokens
            )
            if cost is not None:
                response = response.model_copy(update={"cost_usd": cost})
        await self._store.record(self._scope, self._agent, request, response)
        return response
