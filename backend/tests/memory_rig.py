"""Synthetic journals for analytics tests: closed AI trades, resolved rules-only baselines, declined signals."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.platform.db import models as m
from app.platform.db.session import Database

D = Decimal
TENANT = uuid.UUID(int=31_000)
STRATEGY = uuid.UUID(int=31_001)
T0 = datetime(2026, 1, 5, 8, 0, tzinfo=UTC)  # a Monday


class Seeder:
    def __init__(self, db: Database) -> None:
        self.db, self.n = db, 0

    def uid(self) -> uuid.UUID:
        self.n += 1
        return uuid.UUID(int=32_000 + self.n)

    async def base(self) -> None:
        async with self.db.session(TENANT) as s:
            s.add(m.Tenant(id=TENANT, name="acme", created_at=T0))
            await s.flush()
            s.add(
                m.Strategy(
                    id=STRATEGY,
                    tenant_id=TENANT,
                    name="gold",
                    instrument="XAUUSD",
                    timeframe="M15",
                    state="paper",
                    profile="intraday",
                    config={},
                    created_at=T0,
                )
            )

    async def trade(
        self, *, r: str, confidence: int = 70, at: datetime = T0, hold_minutes: int = 60, session: str = "london", instrument: str = "XAUUSD",
        close_reason: str = "tp", baseline_r: str | None = None, skills: tuple[tuple[str, str], ...] = (("smc-intraday", "1.0.0"),), ai_reviewed: bool = True,
        side: str = "buy", sl: str = "1990", tp: str = "2020", close_price: str | None = None, evidence: bool = True,
    ) -> uuid.UUID:  # fmt: skip
        """A taken, executed, closed trade (+ optionally the rules-only baseline for the same trigger)."""
        rr = D(r)
        did, tid, iid = self.uid(), self.uid(), self.uid()
        closed = at + timedelta(minutes=hold_minutes)
        result = "win" if rr >= D("0.05") else "loss" if rr <= D("-0.05") else "breakeven"
        async with self.db.session(TENANT) as s:
            s.add(m.TriggerEventRow(id=tid, tenant_id=TENANT, strategy_id=STRATEGY, instrument=instrument, timeframe="M15", source="webhook", mode="ai_filter", dedupe_key=f"k{tid.int}", received_at=at))  # fmt: skip
            await s.flush()
            s.add(m.DecisionRow(id=did, tenant_id=TENANT, trigger_id=tid, strategy_id=STRATEGY, take=True, confidence=confidence, ai_reviewed=ai_reviewed,
                                verdict={"trace": ["seeded"], "verdict": {"take": True}, "features": {"session": session}},
                                skill_versions=[{"slug": a, "version": b, "hash": "h"} for a, b in skills], created_at=at,
                                context_hash="c" * 64 if evidence else None, prompt_version="judge@1" if evidence else None, model_id="fake-model" if evidence else None))  # fmt: skip
            await s.flush()
            if evidence:
                s.add(
                    m.AgentReportRow(
                        id=self.uid(),
                        tenant_id=TENANT,
                        decision_id=did,
                        agent="technical",
                        report={"agent": "technical", "failed": False},
                        created_at=at,
                    )
                )
                s.add(m.RiskDecisionRow(id=self.uid(), tenant_id=TENANT, decision_id=did, action="approve", size=D("0.1"), sl=D(sl), tp=D(tp), size_factor=D(1), reasons=[],
                                        ruleset_version="1", requires_manual_confirm=False, created_at=at))  # fmt: skip
                await s.flush()
            s.add(m.OrderIntentRow(id=iid, tenant_id=TENANT, strategy_id=STRATEGY, decision_id=did, idempotency_key=f"dec-{did.hex}", instrument=instrument, venue="paper", environment="PAPER", side=side, qty=D("0.1"), sl=D(sl), created_at=at))  # fmt: skip
            await s.flush()
            s.add(m.PositionRecord(id=self.uid(), tenant_id=TENANT, strategy_id=STRATEGY, decision_id=did, intent_id=iid, instrument=instrument, venue="paper", environment="PAPER",
                                   side=side, qty=D("0.1"), entry_price=D(2000), sl=D(sl), tp=D(tp), venue_position_id=f"P{did.int}", tag="hnyzon:x", risk_amount=D(100), status="closed",
                                   opened_at=at, closed_at=closed, close_price=D(close_price) if close_price else (D(tp) if close_reason == "tp" else D(sl)), close_reason=close_reason, updated_at=closed))  # fmt: skip
            s.add(
                m.OutcomeRow(
                    id=self.uid(),
                    tenant_id=TENANT,
                    decision_id=did,
                    result=result,
                    r_multiple=rr,
                    pnl=rr * 100,
                    fees=D(1),
                    closed_at=closed,
                )
            )
            if baseline_r is not None:
                br = D(baseline_r)
                s.add(m.BaselineResultRow(id=self.uid(), tenant_id=TENANT, decision_id=did, would_take=True, direction=side, size=D("0.1"), sl=D(sl), tp=D(tp), result="win" if br > 0 else "loss",
                                          r_multiple=br, pnl=br * 100, strategy_id=STRATEGY, instrument=instrument, timeframe="M15", entry_price=D(2000), risk_amount=D(100),
                                          opened_at=at, resolved_at=closed, exit_reason="tp" if br > 0 else "sl", reasons=[]))  # fmt: skip
        return did

    async def declined(
        self,
        *,
        baseline_r: str,
        at: datetime = T0,
        confidence: int = 30,
        instrument: str = "XAUUSD",
    ) -> uuid.UUID:
        """A signal the AI declined; the rules-only baseline took it and it resolved to ``baseline_r``."""
        br = D(baseline_r)
        did, tid = self.uid(), self.uid()
        async with self.db.session(TENANT) as s:
            s.add(m.TriggerEventRow(id=tid, tenant_id=TENANT, strategy_id=STRATEGY, instrument=instrument, timeframe="M15", source="webhook", mode="ai_filter", dedupe_key=f"k{tid.int}", received_at=at))  # fmt: skip
            await s.flush()
            s.add(m.DecisionRow(id=did, tenant_id=TENANT, trigger_id=tid, strategy_id=STRATEGY, take=False, confidence=confidence, ai_reviewed=True,
                                verdict={"trace": ["seeded declined"], "verdict": {"take": False}, "features": {"session": "london"}}, skill_versions=[], created_at=at))  # fmt: skip
            await s.flush()
            s.add(m.BaselineResultRow(id=self.uid(), tenant_id=TENANT, decision_id=did, would_take=True, direction="buy", size=D("0.1"), sl=D(1990), tp=D(2020), result="win" if br > 0 else "loss",
                                      r_multiple=br, pnl=br * 100, strategy_id=STRATEGY, instrument=instrument, timeframe="M15", entry_price=D(2000), risk_amount=D(100),
                                      opened_at=at, resolved_at=at + timedelta(hours=1), exit_reason="tp" if br > 0 else "sl", reasons=[]))  # fmt: skip
        return did

    async def fifty_trades(self) -> None:
        """50 closed AI trades: higher confidence wins more often (a calibrated-ish book), plus 12 declined signals."""
        for i in range(50):
            conf = 55 + (i % 4) * 10  # 55, 65, 75, 85
            win_prob_pct = {55: 50, 65: 60, 75: 75, 85: 85}[conf]
            won = (i * 37 % 100) < win_prob_pct
            await self.trade(r="2.0" if won else "-1.0", confidence=conf, at=T0 + timedelta(hours=3 * i), session="london" if i % 2 else "new_york",
                             baseline_r="1.5" if i % 3 else "-1.0", close_reason="tp" if won else "sl")  # fmt: skip
        for j in range(12):
            await self.declined(
                baseline_r="-1.0" if j % 3 else "2.0", at=T0 + timedelta(hours=3 * j + 1)
            )
