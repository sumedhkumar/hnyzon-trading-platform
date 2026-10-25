"""Test helpers: run Alembic programmatically and seed a full decision->fill chain."""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.db import models as m
from tests.builders import T0

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


def _cfg(url: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.attributes["url"] = url
    return cfg


async def migrate_up(url: str) -> None:
    # alembic's env.py calls asyncio.run(); run it off the test's event loop
    await asyncio.to_thread(command.upgrade, _cfg(url), "head")


async def migrate_down(url: str) -> None:
    await asyncio.to_thread(command.downgrade, _cfg(url), "base")


def u(n: int) -> uuid.UUID:
    return uuid.UUID(int=n)


async def seed_chain(s: AsyncSession, tenant: uuid.UUID, base: int) -> dict[str, uuid.UUID]:
    """Insert one row into every append-only table (plus parents). ``base`` keeps ids unique."""
    ids = {
        k: u(base + i)
        for i, k in enumerate(
            [
                "strategy",
                "trigger",
                "decision",
                "report",
                "risk",
                "intent",
                "order",
                "event",
                "fill",
            ],
            start=1,
        )
    }
    s.add(
        m.RuleModuleRow(
            id=u(base + 40), tenant_id=tenant, slug=f"rule-{base}", version=1,
            source="def evaluate(s): return None", source_hash="h", author="t", created_at=T0,
        )
    )  # fmt: skip
    await s.flush()
    s.add(
        m.Skill(
            id=u(base + 30),
            tenant_id=tenant,
            slug=f"sk-{base}",
            name=f"skill {base}",
            created_at=T0,
        )
    )
    await s.flush()
    s.add(
        m.SkillVersion(
            id=u(base + 31), tenant_id=tenant, skill_id=u(base + 30), version="1.0.0", content="x",
            content_hash="h", author="t", created_at=T0,
        )
    )  # fmt: skip
    await s.flush()
    s.add(
        m.LegalAcceptanceRow(
            id=u(base + 50), tenant_id=tenant, user_id=u(base + 51), document="terms",
            version="2026-10-01", accepted_at=T0, jurisdiction="GB",
        )
    )  # fmt: skip
    await s.flush()
    s.add(
        m.Strategy(
            id=ids["strategy"], tenant_id=tenant, name=f"s{base}", instrument="XAUUSD",
            timeframe="M15", created_at=T0,
        )
    )  # fmt: skip
    await s.flush()
    s.add(
        m.TriggerEventRow(
            id=ids["trigger"], tenant_id=tenant, strategy_id=ids["strategy"], instrument="XAUUSD",
            timeframe="M15", source="webhook", mode="ai_filter", dedupe_key=f"k{base}",
            received_at=T0,
        )
    )  # fmt: skip
    await s.flush()
    s.add(
        m.DecisionRow(
            id=ids["decision"], tenant_id=tenant, trigger_id=ids["trigger"],
            strategy_id=ids["strategy"], take=True, confidence=70, created_at=T0,
        )
    )  # fmt: skip
    await s.flush()
    s.add(
        m.TriggerStatusHistory(
            id=u(base + 20), tenant_id=tenant, trigger_id=ids["trigger"], seq=1,
            to_status="received", ts=T0,
        )
    )  # fmt: skip
    await s.flush()
    s.add_all(
        [
            m.AgentReportRow(
                id=ids["report"], tenant_id=tenant, decision_id=ids["decision"],
                agent="technical", report={"headline": "x"}, created_at=T0,
            ),
            m.RiskDecisionRow(
                id=ids["risk"], tenant_id=tenant, decision_id=ids["decision"], action="approve",
                size=Decimal("0.10"), sl=Decimal("1995"), size_factor=Decimal(1),
                ruleset_version="t", created_at=T0,
            ),
            m.OrderIntentRow(
                id=ids["intent"], tenant_id=tenant, strategy_id=ids["strategy"],
                decision_id=ids["decision"], idempotency_key=f"idem-{base}", instrument="XAUUSD",
                venue="paper", environment="PAPER", side="buy", qty=Decimal("0.001"),
                sl=Decimal("1995"), created_at=T0,
            ),
        ]
    )  # fmt: skip
    await s.flush()
    s.add(
        m.OrderRow(
            id=ids["order"], tenant_id=tenant, intent_id=ids["intent"], instrument="XAUUSD",
            side="buy", qty=Decimal("0.001"), created_at=T0,
        )
    )  # fmt: skip
    await s.flush()
    s.add_all(
        [
            m.OrderEvent(
                id=ids["event"], tenant_id=tenant, order_id=ids["order"], seq=1, state="created",
                created_at=T0,
            ),
            m.FillRow(
                id=ids["fill"], tenant_id=tenant, order_id=ids["order"], price=Decimal("2005"),
                qty=Decimal("0.001"), time=T0,
            ),
        ]
    )  # fmt: skip
    await s.flush()
    return ids
