"""Wiring for execution tests: real DB, PaperBroker on a scriptable feed, real executor."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

from app.brokers.paper import PaperBroker, PaperConfig
from app.brokers.registry import BrokerHandle, BrokerRegistry
from app.core.clock import FakeClock, SequentialIdGenerator
from app.core.config import Settings, load_settings
from app.core.enums import Environment, RiskAction, Side, TriggerMode, Venue
from app.core.models import RiskDecision
from app.execution.executor import ExecutionRequest, Executor
from app.execution.killswitch_store import KillSwitchStore
from app.execution.store import ExecutionStore
from app.platform.db import models as m
from app.platform.db.session import Database
from tests.fakes import ManualFeed

D = Decimal
TENANT = uuid.UUID(int=9001)
STRATEGY = uuid.UUID(int=4242)


def approved(**kw: Any) -> RiskDecision:
    base: dict[str, Any] = dict(
        action=RiskAction.APPROVE, size=D("0.10"), sl=D("1991.75"), tp=D("2016.50"), ruleset_version="t",
        requires_manual_confirm=False, entry_price=D("2000.30"), risk_amount=D("82.5"), risk_pct_used=D("0.8"),
    )  # fmt: skip
    return RiskDecision(**{**base, **kw})


class ExecRig:
    def __init__(self, db: Database, clock: FakeClock, **settings: Any) -> None:
        self.db, self.clock = db, clock
        self.ids = SequentialIdGenerator(50_000)
        self.feed = ManualFeed(clock)
        self.feed.set("XAUUSD", "2000.00", "2000.30")
        self.broker = PaperBroker(clock, self.feed, config=PaperConfig())
        self.settings: Settings = load_settings(
            unknown_resolve_delay_seconds=0, order_timeout_seconds=0.5, **settings
        )
        self.registry = BrokerRegistry()
        self.handle = BrokerHandle(
            "paper-1", self.broker, Venue.PAPER, Environment.PAPER, "paper-****0001"
        )
        self.registry.register(self.handle)
        self.store = ExecutionStore(db, clock, self.ids)
        self.ks = KillSwitchStore(db, clock, self.ids)

        async def no_sleep(_: float) -> None:
            return None

        self.executor = Executor(
            self.store, self.registry, self.ks, self.settings, clock, self.ids, sleep=no_sleep
        )
        self._n = 0

    async def setup(self) -> ExecRig:
        async with self.db.session(TENANT) as s:
            s.add(m.Tenant(id=TENANT, name="acme", created_at=self.clock.now()))
            await s.flush()
            s.add(m.Strategy(id=STRATEGY, tenant_id=TENANT, name="gold", instrument="XAUUSD", timeframe="M15",
                             state="paper", config={}, created_at=self.clock.now()))  # fmt: skip
        return self

    async def decision(self) -> uuid.UUID:
        """Insert trigger_event + decision rows (FK parents of an order intent)."""
        self._n += 1
        tid, did = uuid.UUID(int=70_000 + self._n), uuid.UUID(int=80_000 + self._n)
        async with self.db.session(TENANT) as s:
            s.add(m.TriggerEventRow(id=tid, tenant_id=TENANT, strategy_id=STRATEGY, instrument="XAUUSD", timeframe="M15",
                                    source="webhook", mode="ai_filter", dedupe_key=f"k{self._n}", received_at=self.clock.now()))  # fmt: skip
            await s.flush()
            s.add(m.DecisionRow(id=did, tenant_id=TENANT, trigger_id=tid, strategy_id=STRATEGY, take=True, confidence=70,
                                created_at=self.clock.now()))  # fmt: skip
        return did

    async def request(self, **kw: Any) -> ExecutionRequest:
        base: dict[str, Any] = dict(
            tenant_id=TENANT, strategy_id=STRATEGY, decision_id=await self.decision(), broker_key="paper-1",
            instrument="XAUUSD", side=Side.BUY, mode=TriggerMode.AI_FILTER, risk=approved(),
        )  # fmt: skip
        return ExecutionRequest(**{**base, **kw})
