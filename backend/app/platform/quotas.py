"""Plans, quotas and metered usage (FR-M11-05, FR-M11-06).

Usage is *derived* from the tables that already record it (strategies, broker accounts, trigger events, ``llm_usage``) instead of a
second set of counters that could drift from them. A plan is data (``config/plans.yaml`` or the built-in defaults); the quota service
answers "may this tenant add one more X?" and raises ``QuotaExceeded`` with what to do about it. The LLM money cap is *graceful*:
the existing per-strategy budget (triggers/budget) degrades to rules-only when it is spent; the plan's daily cap is the ceiling that
budget may not exceed.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import func, select

from app.core.errors import ConfigError, HnyzonError
from app.core.interfaces import Clock
from app.platform.db.models import BrokerAccount, LlmUsage, Strategy, Tenant, TriggerEventRow
from app.platform.db.session import Database

UNLIMITED = -1


class QuotaExceeded(HnyzonError):
    code = "quota_exceeded"
    status = 402


@dataclass(frozen=True)
class Plan:
    name: str
    max_strategies: int
    max_brokers: int
    max_triggers_per_day: int
    max_llm_usd_per_day: Decimal
    max_replay_runs_per_month: int
    live_trading: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "max_strategies": self.max_strategies, "max_brokers": self.max_brokers,
            "max_triggers_per_day": self.max_triggers_per_day, "max_llm_usd_per_day": format(self.max_llm_usd_per_day, "f"),
            "max_replay_runs_per_month": self.max_replay_runs_per_month, "live_trading": self.live_trading,
        }  # fmt: skip


DEFAULT_PLANS: dict[str, Plan] = {
    "self_host": Plan("self_host", UNLIMITED, UNLIMITED, UNLIMITED, Decimal("-1"), UNLIMITED, True),
    "free": Plan("free", 2, 1, 50, Decimal("0.50"), 5, False),
    "pro": Plan("pro", 10, 3, 500, Decimal("10"), 100, True),
    "team": Plan("team", 50, 10, 5000, Decimal("100"), UNLIMITED, True),
}
_FIELDS = {
    "max_strategies",
    "max_brokers",
    "max_triggers_per_day",
    "max_llm_usd_per_day",
    "max_replay_runs_per_month",
    "live_trading",
}


def load_plans(path: Path | None) -> dict[str, Plan]:
    """Built-in plans, replaced by the YAML file when one is configured. A malformed file is a startup error, never a silent default."""
    if path is None:
        return dict(DEFAULT_PLANS)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"plans file unreadable: {exc}", missing_input="plans_file") from exc
    plans: dict[str, Plan] = {}
    for name, body in (raw.get("plans") or {}).items():
        if not isinstance(body, dict) or set(body) != _FIELDS:
            raise ConfigError(
                f"plan '{name}' must define exactly: {', '.join(sorted(_FIELDS))}",
                missing_input="plans_file",
            )
        try:
            plans[str(name)] = Plan(
                str(name), int(body["max_strategies"]), int(body["max_brokers"]), int(body["max_triggers_per_day"]),
                Decimal(str(body["max_llm_usd_per_day"])), int(body["max_replay_runs_per_month"]), bool(body["live_trading"]),
            )  # fmt: skip
        except (ValueError, ArithmeticError) as exc:
            raise ConfigError(
                f"plan '{name}' has a non-numeric limit", missing_input="plans_file"
            ) from exc
    if "self_host" not in plans:
        plans["self_host"] = DEFAULT_PLANS["self_host"]
    return plans


class QuotaService:
    def __init__(self, db: Database, clock: Clock, plans: dict[str, Plan]) -> None:
        self._db, self._clock, self._plans = db, clock, plans

    async def plan_of(self, tenant_id: uuid.UUID) -> Plan:
        async with self._db.session(tenant_id) as s:
            name = (
                await s.execute(select(Tenant.plan).where(Tenant.id == tenant_id))
            ).scalar_one_or_none() or "self_host"
        return (
            self._plans.get(name) or self._plans["free"]
        )  # an unknown plan name gets the most restrictive paid-free plan, never unlimited

    async def set_plan(self, tenant_id: uuid.UUID, name: str) -> Plan:
        if name not in self._plans:
            raise QuotaExceeded(f"unknown plan '{name}'")
        async with self._db.session(tenant_id) as s:
            tenant = (await s.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one()
            tenant.plan = name
        return self._plans[name]

    async def usage(self, tenant_id: uuid.UUID) -> dict[str, Any]:
        now: datetime = self._clock.now()
        day_start = datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)
        month_start = day_start.replace(day=1)
        async with self._db.session(tenant_id) as s:
            strategies = (await s.execute(select(func.count()).select_from(Strategy))).scalar_one()
            brokers = (
                await s.execute(
                    select(func.count())
                    .select_from(BrokerAccount)
                    .where(BrokerAccount.env != "paper")
                )
            ).scalar_one()
            triggers = (
                await s.execute(
                    select(func.count())
                    .select_from(TriggerEventRow)
                    .where(TriggerEventRow.received_at >= day_start)
                )
            ).scalar_one()
            tokens = (
                await s.execute(
                    select(
                        func.coalesce(func.sum(LlmUsage.input_tokens + LlmUsage.output_tokens), 0)
                    ).where(LlmUsage.created_at >= month_start)
                )
            ).scalar_one()
            costs = (
                (await s.execute(select(LlmUsage.cost_usd).where(LlmUsage.created_at >= day_start)))
                .scalars()
                .all()
            )
        return {
            "strategies": int(strategies), "brokers": int(brokers), "triggers_today": int(triggers),
            "llm_tokens_month": int(tokens), "llm_usd_today": format(sum((c for c in costs if c is not None), Decimal("0")), "f"),
            "llm_unpriced_calls_today": sum(1 for c in costs if c is None),
            "period_start": day_start.isoformat(), "tomorrow": (day_start + timedelta(days=1)).isoformat(),
        }  # fmt: skip

    async def check_strategy(self, tenant_id: uuid.UUID) -> None:
        plan, usage = await self.plan_of(tenant_id), await self.usage(tenant_id)
        if plan.max_strategies != UNLIMITED and usage["strategies"] >= plan.max_strategies:
            raise QuotaExceeded(
                f"the {plan.name} plan allows {plan.max_strategies} strategies; archive one or change plan",
                missing_input="plan",
            )

    async def check_broker(self, tenant_id: uuid.UUID, *, live: bool) -> None:
        plan, usage = await self.plan_of(tenant_id), await self.usage(tenant_id)
        if live and not plan.live_trading:
            raise QuotaExceeded(
                f"the {plan.name} plan is paper-only; live broker accounts need a plan with live trading",
                missing_input="plan",
            )
        if plan.max_brokers != UNLIMITED and usage["brokers"] >= plan.max_brokers:
            raise QuotaExceeded(
                f"the {plan.name} plan allows {plan.max_brokers} linked broker accounts",
                missing_input="plan",
            )

    async def triggers_allowed(self, tenant_id: uuid.UUID) -> bool:
        """False once today's trigger allowance is spent: the dispatcher records the trigger as skipped rather than judging it."""
        plan, usage = await self.plan_of(tenant_id), await self.usage(tenant_id)
        return (
            plan.max_triggers_per_day == UNLIMITED
            or usage["triggers_today"] < plan.max_triggers_per_day
        )

    async def llm_cap(self, tenant_id: uuid.UUID, requested: Decimal) -> Decimal:
        """The effective daily LLM ceiling: the smaller of what the strategy asked for and what the plan pays for."""
        plan = await self.plan_of(tenant_id)
        return (
            requested if plan.max_llm_usd_per_day < 0 else min(requested, plan.max_llm_usd_per_day)
        )

    async def ai_stop_reason(self, tenant_id: uuid.UUID) -> str | None:
        """Why the plan stops AI work for the rest of today (trigger allowance or LLM spend used up), or None. Never zero-cost by guesswork:
        unpriced calls are counted by the budget checker, not here."""
        plan, usage = await self.plan_of(tenant_id), await self.usage(tenant_id)
        if (
            plan.max_triggers_per_day != UNLIMITED
            and usage["triggers_today"] >= plan.max_triggers_per_day
        ):
            return f"the {plan.name} plan allows {plan.max_triggers_per_day} triggers a day; the allowance renews at midnight UTC"
        spent = Decimal(usage["llm_usd_today"])
        if plan.max_llm_usd_per_day >= 0 and spent >= plan.max_llm_usd_per_day:
            return f"the {plan.name} plan's AI spend cap of ${plan.max_llm_usd_per_day} a day is used up (${spent} spent); it renews at midnight UTC"
        return None

    async def allows_live(self, tenant_id: uuid.UUID) -> bool:
        return (await self.plan_of(tenant_id)).live_trading
