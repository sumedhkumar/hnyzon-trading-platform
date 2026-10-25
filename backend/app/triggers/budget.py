"""Per-strategy / per-tenant trigger and LLM-spend budgets (FR-M2-05).

Over budget never drops a trigger: the ingestor either QUEUES it (released when the window rolls
over) or lets it BYPASS the AI as ``rules_only`` (flagged), and the user-visible reason states the
limit, the usage and when it will clear.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.db.models import LlmUsage, TriggerEventRow

OnExceed = Literal["queue", "bypass"]


@dataclass(frozen=True)
class BudgetPolicy:
    max_triggers_per_hour: int
    max_llm_usd_per_day: Decimal
    on_exceed: OnExceed = "queue"

    @classmethod
    def from_config(
        cls, config: dict[str, Any] | None, *, default_per_hour: int, default_usd_per_day: Decimal
    ) -> BudgetPolicy:
        cfg = (config or {}).get("budget", {}) or {}
        on_exceed = cfg.get("on_exceed", "queue")
        if on_exceed not in ("queue", "bypass"):
            on_exceed = "queue"  # unknown value: the safe, lossless choice
        return cls(
            max_triggers_per_hour=int(cfg.get("max_triggers_per_hour", default_per_hour)),
            max_llm_usd_per_day=Decimal(str(cfg.get("max_llm_usd_per_day", default_usd_per_day))),
            on_exceed=on_exceed,
        )


@dataclass(frozen=True)
class BudgetDecision:
    ok: bool
    kind: Literal["triggers_per_hour", "llm_spend", "plan_limit"] | None = None
    reason: str | None = None
    release_at: datetime | None = None
    unpriced_calls: int = 0  # LLM calls today with unknown cost: noted, never counted as free


def _next_hour(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def next_midnight(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(
        days=1
    )


class BudgetChecker:
    async def check(
        self, session: AsyncSession, tenant_id: uuid.UUID, strategy_id: uuid.UUID, now: datetime,
        policy: BudgetPolicy,
    ) -> BudgetDecision:  # fmt: skip
        window_start = now - timedelta(hours=1)
        used = int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(TriggerEventRow)
                    .where(
                        TriggerEventRow.tenant_id == tenant_id,
                        TriggerEventRow.strategy_id == strategy_id,
                        TriggerEventRow.admitted_at >= window_start,
                    )
                )
            ).scalar_one()
        )
        if used >= policy.max_triggers_per_hour:
            oldest = (
                await session.execute(
                    select(func.min(TriggerEventRow.admitted_at)).where(
                        TriggerEventRow.tenant_id == tenant_id,
                        TriggerEventRow.strategy_id == strategy_id,
                        TriggerEventRow.admitted_at >= window_start,
                    )
                )
            ).scalar_one()
            release = (oldest + timedelta(hours=1)) if oldest else _next_hour(now)
            return BudgetDecision(
                False, "triggers_per_hour",
                f"budget: {used}/{policy.max_triggers_per_hour} triggers in the last hour; "
                f"clears at {release.astimezone(UTC):%H:%M} UTC",
                release,
            )  # fmt: skip

        day_start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        costs = (
            (
                await session.execute(
                    select(LlmUsage.cost_usd).where(
                        LlmUsage.tenant_id == tenant_id, LlmUsage.created_at >= day_start
                    )
                )
            )
            .scalars()
            .all()
        )
        unpriced = sum(1 for c in costs if c is None)  # exact Decimal math in Python, not SQL
        spent = sum((c for c in costs if c is not None), Decimal(0))
        spent_dec = spent
        if spent_dec >= policy.max_llm_usd_per_day:
            return BudgetDecision(
                False, "llm_spend",
                f"budget: LLM spend ${spent_dec:.2f} of ${policy.max_llm_usd_per_day:.2f} today; "
                f"resets at 00:00 UTC",
                next_midnight(now), unpriced,
            )  # fmt: skip
        return BudgetDecision(True, unpriced_calls=unpriced)
