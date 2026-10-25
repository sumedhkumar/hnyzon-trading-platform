"""Deterministic builders for every domain model (used across all module test suites)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from app.core.enums import (
    Environment,
    OrderState,
    OutcomeResult,
    Provenance,
    RiskAction,
    Side,
    TriggerSource,
    Venue,
)
from app.core.models import (
    AccountState,
    AdvisoryLevels,
    AgentReport,
    BaselineResult,
    CalendarEvent,
    CalendarWindow,
    Candle,
    ChartContext,
    Claim,
    Fill,
    Impact,
    Indicator,
    InstrumentSpec,
    MarketSnapshot,
    NewsBundle,
    NewsItem,
    Order,
    OrderIntent,
    Outcome,
    Position,
    RiskDecision,
    RiskReason,
    TriggerEvent,
    Verdict,
)

T0 = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
TENANT = UUID(int=100)
STRATEGY = UUID(int=200)
DECISION = UUID(int=300)


def uid(n: int) -> UUID:
    return UUID(int=n)


def candle(**kw: object) -> Candle:
    base: dict[str, object] = dict(
        time=T0, open=Decimal("2000"), high=Decimal("2010"), low=Decimal("1995"),
        close=Decimal("2005"), volume=Decimal("120"),
    )  # fmt: skip
    return Candle(**{**base, **kw})  # type: ignore[arg-type]


def snapshot(**kw: object) -> MarketSnapshot:
    base: dict[str, object] = dict(
        instrument="XAUUSD", timeframe="M15", generated_at=T0, source="fake",
        candles=(candle(),), indicators=(Indicator(name="atr14", value=Decimal("5.5")),),
        session="london", spread=Decimal("0.3"),
    )  # fmt: skip
    return MarketSnapshot(**{**base, **kw})  # type: ignore[arg-type]


def news_bundle() -> NewsBundle:
    item = NewsItem(headline="Gold steadies", source="rss", published_at=T0, sanitized=True)
    return NewsBundle(items=(item,), generated_at=T0, source="rss")


def calendar_window() -> CalendarWindow:
    ev = CalendarEvent(time=T0, currency="USD", title="CPI", impact=Impact.HIGH)
    return CalendarWindow(events=(ev,), window_start=T0, window_end=T0, generated_at=T0)


def chart_context() -> ChartContext:
    return ChartContext(available=False)


def trigger(**kw: object) -> TriggerEvent:
    base: dict[str, object] = dict(
        id=uid(1), tenant_id=TENANT, strategy_id=STRATEGY, instrument="XAUUSD", timeframe="M15",
        direction=Side.BUY, source=TriggerSource.WEBHOOK, bar_time=T0, received_at=T0,
    )  # fmt: skip
    return TriggerEvent(**{**base, **kw})  # type: ignore[arg-type]


def agent_report() -> AgentReport:
    return AgentReport(
        agent="technical",
        headline="Uptrend",
        claims=(Claim(text="EMA20>EMA50", provenance=Provenance.LIVE),),
        advisory_levels=AdvisoryLevels(entry=Decimal("2005"), stop=Decimal("1995")),
    )


def verdict(**kw: object) -> Verdict:
    base: dict[str, object] = dict(
        take=True, direction=Side.BUY, confidence=70, thesis="trend + sweep",
    )  # fmt: skip
    return Verdict(**{**base, **kw})  # type: ignore[arg-type]


def risk_decision(**kw: object) -> RiskDecision:
    base: dict[str, object] = dict(
        action=RiskAction.APPROVE, size=Decimal("0.10"), sl=Decimal("1995"), tp=Decimal("2020"),
        reasons=(RiskReason(rule="sizing", outcome="pass", detail="1% risk"),),
        ruleset_version="2026.1",
    )  # fmt: skip
    return RiskDecision(**{**base, **kw})  # type: ignore[arg-type]


def order_intent(**kw: object) -> OrderIntent:
    base: dict[str, object] = dict(
        id=uid(2), tenant_id=TENANT, strategy_id=STRATEGY, decision_id=DECISION,
        idempotency_key="dec-0000000300", instrument="XAUUSD", venue=Venue.PAPER,
        environment=Environment.PAPER, side=Side.BUY, qty=Decimal("0.10"), sl=Decimal("1995"),
        tp=Decimal("2020"), tags=("hnyzon:s1",),
    )  # fmt: skip
    return OrderIntent(**{**base, **kw})  # type: ignore[arg-type]


def order(**kw: object) -> Order:
    base: dict[str, object] = dict(
        id=uid(3), tenant_id=TENANT, intent_id=uid(2), instrument="XAUUSD", side=Side.BUY,
        qty=Decimal("0.10"), state=OrderState.ACKED, created_at=T0, updated_at=T0,
    )  # fmt: skip
    return Order(**{**base, **kw})  # type: ignore[arg-type]


def fill() -> Fill:
    return Fill(
        id=uid(4), tenant_id=TENANT, order_id=uid(3), price=Decimal("2005"),
        qty=Decimal("0.10"), fee=Decimal("0.2"), time=T0,
    )  # fmt: skip


def position() -> Position:
    return Position(
        id="p1", instrument="XAUUSD", venue=Venue.PAPER, side=Side.BUY, qty=Decimal("0.10"),
        entry_price=Decimal("2005"), opened_at=T0, tags=("hnyzon:s1",),
    )  # fmt: skip


def account() -> AccountState:
    return AccountState(
        account_ref="acct-****1234", venue=Venue.PAPER, environment=Environment.PAPER,
        currency="USD", equity=Decimal("10000"), balance=Decimal("10000"),
        day_start_balance=Decimal("10000"), as_of=T0,
    )  # fmt: skip


def outcome() -> Outcome:
    return Outcome(
        decision_id=DECISION, result=OutcomeResult.WIN, r_multiple=Decimal("1.5"),
        pnl=Decimal("150"), mae=Decimal("-20"), mfe=Decimal("200"), closed_at=T0,
    )  # fmt: skip


def baseline() -> BaselineResult:
    return BaselineResult(decision_id=DECISION, would_take=True, direction=Side.BUY)


def spec() -> InstrumentSpec:
    from app.core.instruments import InstrumentMaster

    return InstrumentMaster.from_yaml().resolve("XAUUSD", Venue.MT5)


ALL_BUILDERS = {
    "snapshot": snapshot, "news_bundle": news_bundle, "calendar_window": calendar_window,
    "chart_context": chart_context, "trigger": trigger, "agent_report": agent_report,
    "verdict": verdict, "risk_decision": risk_decision, "order_intent": order_intent,
    "order": order, "fill": fill, "position": position, "account": account,
    "outcome": outcome, "baseline": baseline, "spec": spec,
}  # fmt: skip
