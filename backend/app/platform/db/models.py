"""SQLAlchemy 2 ORM for the PRD section 8 data model.

Rules (ADR 0002):
* every table except ``tenant`` (keyed by ``id``) and the shared reference table ``instrument``
  carries ``tenant_id NOT NULL`` and is protected by Postgres RLS + an ORM-level tenant guard;
* ``APPEND_ONLY`` tables reject UPDATE/DELETE via DB triggers; order state changes are new
  ``order_event`` rows;
* money/quantity columns are ``DecimalType`` (never float); datetimes are tz-aware UTC.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    ForeignKey,
    Integer,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.platform.db.types import DecimalType, JsonType, UtcDateTime

NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


def _id() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, primary_key=True)


def _tenant() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, ForeignKey("tenant.id"), nullable=False, index=True)


class Tenant(Base):
    __tablename__ = "tenant"
    id: Mapped[uuid.UUID] = _id()
    name: Mapped[str] = mapped_column(String(200), unique=True)
    status: Mapped[str] = mapped_column(String(20), default="active")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    plan: Mapped[str] = mapped_column(String(40), default="self_host", server_default="self_host")


class Instrument(Base):
    """Shared reference data (FR-M1-02); the one deliberate non-tenant table."""

    __tablename__ = "instrument"
    __table_args__ = (UniqueConstraint("canonical", "venue"),)
    id: Mapped[uuid.UUID] = _id()
    canonical: Mapped[str] = mapped_column(String(64))
    venue: Mapped[str] = mapped_column(String(16))
    venue_symbol: Mapped[str] = mapped_column(String(64))
    market_type: Mapped[str] = mapped_column(String(24))
    spec: Mapped[dict[str, Any]] = mapped_column(JsonType)


class AppUser(Base):
    __tablename__ = "app_user"
    __table_args__ = (UniqueConstraint("tenant_id", "email"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    email: Mapped[str] = mapped_column(String(320))
    role: Mapped[str] = mapped_column(String(16), default="owner")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    # --- Module 8: local accounts (managed identity providers leave these empty) ---
    password_hash: Mapped[str | None] = mapped_column(String(300))
    totp_secret: Mapped[str | None] = mapped_column(String(64))
    mfa_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    failed_logins: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    locked_until: Mapped[datetime | None] = mapped_column(UtcDateTime)
    totp_last_step: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")


class BrokerAccount(Base):
    __tablename__ = "broker_account"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    venue: Mapped[str] = mapped_column(String(16))
    env: Mapped[str] = mapped_column(String(8))  # paper|demo|live
    label: Mapped[str] = mapped_column(String(100))
    key_ref: Mapped[str | None] = mapped_column(String(200))  # pointer into the key vault only
    account_ref_masked: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class Strategy(Base):
    __tablename__ = "strategy"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    name: Mapped[str] = mapped_column(String(200))
    instrument: Mapped[str] = mapped_column(String(64))
    timeframe: Mapped[str] = mapped_column(String(8))
    trigger_mode: Mapped[str] = mapped_column(String(16), default="ai_filter")
    profile: Mapped[str] = mapped_column(String(16), default="intraday")
    state: Mapped[str] = mapped_column(String(16), default="draft")
    config: Mapped[dict[str, Any]] = mapped_column(JsonType, default=dict)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class Skill(Base):
    __tablename__ = "skill"
    __table_args__ = (UniqueConstraint("tenant_id", "slug"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    slug: Mapped[str] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(String(200))
    # the version agents load (FR-M4-01). Rollback = point this at an older version; no row is ever deleted.
    active_version: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class SkillVersion(Base):
    __tablename__ = "skill_version"
    __table_args__ = (UniqueConstraint("skill_id", "version"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    skill_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("skill.id"))
    version: Mapped[str] = mapped_column(String(32))
    content: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64))
    author: Mapped[str] = mapped_column(String(100), default="user")
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class StrategySkill(Base):
    __tablename__ = "strategy_skill"
    strategy_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("strategy.id"), primary_key=True)
    skill_version_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("skill_version.id"), primary_key=True
    )
    tenant_id: Mapped[uuid.UUID] = _tenant()
    pinned: Mapped[bool] = mapped_column(
        Boolean, default=False
    )  # False: follow the skill's active version


class SkillDiffProposalRow(Base):
    """FR-M4-06: a PROPOSED change to a skill with its evidence. Applying it needs an explicit human approval."""

    __tablename__ = "skill_diff_proposal"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    skill_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("skill.id"))
    base_version: Mapped[str] = mapped_column(String(32))
    diff: Mapped[str] = mapped_column(Text)  # unified diff against the base version's text
    summary: Mapped[str] = mapped_column(Text, default="")
    evidence_trade_ids: Mapped[list[Any]] = mapped_column(JsonType, default=list)
    status: Mapped[str] = mapped_column(
        String(10), default="proposed"
    )  # proposed|approved|rejected|stale
    proposed_by: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    decided_by: Mapped[str | None] = mapped_column(String(100))
    decided_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    resulting_version: Mapped[str | None] = mapped_column(String(32))


class TriggerEventRow(Base):
    __tablename__ = "trigger_event"
    __table_args__ = (UniqueConstraint("tenant_id", "dedupe_key"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    strategy_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("strategy.id"))
    instrument: Mapped[str] = mapped_column(String(64))
    timeframe: Mapped[str] = mapped_column(String(8))
    direction: Mapped[str | None] = mapped_column(String(8))
    source: Mapped[str] = mapped_column(String(16))
    mode: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="received")  # mutable inbox state
    dedupe_key: Mapped[str] = mapped_column(String(300))
    bar_time: Mapped[datetime | None] = mapped_column(UtcDateTime)
    raw: Mapped[dict[str, Any]] = mapped_column(JsonType, default=dict)
    received_at: Mapped[datetime] = mapped_column(UtcDateTime)
    # --- Module 2 ---
    duplicate_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    status_reason: Mapped[str | None] = mapped_column(Text)  # user-visible why (queued, blocked...)
    updated_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    queued_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    admitted_at: Mapped[datetime | None] = mapped_column(UtcDateTime)  # consumed trigger budget
    mode_override: Mapped[str | None] = mapped_column(
        String(16)
    )  # e.g. budget bypass -> rules_only
    coalesced_into: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class TriggerStatusHistory(Base):
    """Append-only audit of every trigger status change (FR-M2-09); powers SSE resume."""

    __tablename__ = "trigger_status_history"
    __table_args__ = (UniqueConstraint("trigger_id", "seq"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    trigger_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("trigger_event.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    from_status: Mapped[str | None] = mapped_column(String(16))
    to_status: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(Text)
    ts: Mapped[datetime] = mapped_column(UtcDateTime)


class WebhookCredential(Base):
    """Webhook credential metadata. The secret itself lives in the key vault (``secret_ref``)."""

    __tablename__ = "webhook_credential"
    # id format whk_<tenant uuid hex>_<random>: the tenant is derivable BEFORE any RLS-scoped read
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    tenant_id: Mapped[uuid.UUID] = _tenant()
    label: Mapped[str] = mapped_column(String(100))
    auth_mode: Mapped[str] = mapped_column(String(8))  # token | hmac
    secret_ref: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    last_used_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class RiskLimitsRow(Base):
    """Effective risk limits + pending loosenings (cooling-off, FR-M6-14). scope = 'tenant' or a strategy id."""

    __tablename__ = "risk_limits"
    __table_args__ = (UniqueConstraint("tenant_id", "scope"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    scope: Mapped[str] = mapped_column(String(64))
    record: Mapped[dict[str, Any]] = mapped_column(JsonType)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime)


class PositionRecord(Base):
    """Internal view of a position this system opened (reconciled against the venue, FR-M7-08)."""

    __tablename__ = "position_record"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    strategy_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("strategy.id"))
    decision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("decision.id"))
    intent_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("order_intent.id"), unique=True)
    instrument: Mapped[str] = mapped_column(String(64))
    venue: Mapped[str] = mapped_column(String(16))
    environment: Mapped[str] = mapped_column(String(8))
    side: Mapped[str] = mapped_column(String(8))
    qty: Mapped[Decimal] = mapped_column(DecimalType)
    entry_price: Mapped[Decimal] = mapped_column(DecimalType)
    sl: Mapped[Decimal | None] = mapped_column(DecimalType)
    tp: Mapped[Decimal | None] = mapped_column(DecimalType)
    venue_position_id: Mapped[str | None] = mapped_column(String(100))
    tag: Mapped[str] = mapped_column(String(64))
    risk_amount: Mapped[Decimal | None] = mapped_column(
        DecimalType
    )  # money risked at the stop (R = 1)
    mgmt_state: Mapped[dict[str, Any] | None] = mapped_column(
        JsonType
    )  # break-even / partial / trail flags
    status: Mapped[str] = mapped_column(String(10), default="open")  # open | closed
    opened_at: Mapped[datetime] = mapped_column(UtcDateTime)
    closed_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    close_price: Mapped[Decimal | None] = mapped_column(DecimalType)
    close_reason: Mapped[str | None] = mapped_column(String(32))
    realized_pnl: Mapped[Decimal | None] = mapped_column(DecimalType)
    fees: Mapped[Decimal | None] = mapped_column(DecimalType)
    mae: Mapped[Decimal | None] = mapped_column(DecimalType)
    mfe: Mapped[Decimal | None] = mapped_column(DecimalType)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime)


class EquitySnapshotRow(Base):
    """Account equity over time: the high-water mark for the drawdown cap and the equity curve for analytics."""

    __tablename__ = "equity_snapshot"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    account_ref: Mapped[str] = mapped_column(String(64), index=True)
    venue: Mapped[str] = mapped_column(String(16))
    environment: Mapped[str] = mapped_column(String(8))
    currency: Mapped[str] = mapped_column(String(8))
    equity: Mapped[Decimal] = mapped_column(DecimalType)
    balance: Mapped[Decimal] = mapped_column(DecimalType)
    floating_pnl: Mapped[Decimal] = mapped_column(DecimalType)
    realized_today: Mapped[Decimal] = mapped_column(DecimalType)
    ts: Mapped[datetime] = mapped_column(UtcDateTime, index=True)


class KillSwitchRow(Base):
    """Kill-switch state per scope ('tenant' or a strategy id). Engaged blocks new entries (FR-M6-13)."""

    __tablename__ = "kill_switch"
    __table_args__ = (UniqueConstraint("tenant_id", "scope"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    scope: Mapped[str] = mapped_column(String(64))
    state: Mapped[dict[str, Any]] = mapped_column(JsonType)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime)


class DecisionRow(Base):
    __tablename__ = "decision"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    trigger_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("trigger_event.id"))
    strategy_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("strategy.id"))
    verdict: Mapped[dict[str, Any] | None] = mapped_column(JsonType)
    take: Mapped[bool | None] = mapped_column(Boolean)
    confidence: Mapped[int | None] = mapped_column(Integer)
    ai_reviewed: Mapped[bool] = mapped_column(Boolean, default=True)
    block_reason: Mapped[str | None] = mapped_column(Text)
    # reproducibility (NFR Observability): context stored by hash + reference
    context_hash: Mapped[str | None] = mapped_column(String(64))
    context_ref: Mapped[str | None] = mapped_column(String(300))
    prompt_version: Mapped[str | None] = mapped_column(String(64))
    model_id: Mapped[str | None] = mapped_column(String(100))
    skill_versions: Mapped[list[Any]] = mapped_column(JsonType, default=list)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class AgentReportRow(Base):
    __tablename__ = "agent_report"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    decision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("decision.id"))
    agent: Mapped[str] = mapped_column(String(32))
    report: Mapped[dict[str, Any]] = mapped_column(JsonType)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class RiskDecisionRow(Base):
    __tablename__ = "risk_decision"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    decision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("decision.id"))
    action: Mapped[str] = mapped_column(String(8))
    size: Mapped[Decimal] = mapped_column(DecimalType)
    sl: Mapped[Decimal | None] = mapped_column(DecimalType)
    tp: Mapped[Decimal | None] = mapped_column(DecimalType)
    size_factor: Mapped[Decimal] = mapped_column(DecimalType)
    reasons: Mapped[list[Any]] = mapped_column(JsonType, default=list)
    ruleset_version: Mapped[str] = mapped_column(String(32))
    requires_manual_confirm: Mapped[bool] = mapped_column(Boolean, default=True)
    # needed to execute a decision later (manual confirmation) without re-running the engine
    entry_price: Mapped[Decimal | None] = mapped_column(DecimalType)
    risk_amount: Mapped[Decimal | None] = mapped_column(DecimalType)
    risk_pct_used: Mapped[Decimal | None] = mapped_column(DecimalType)
    calibration_status: Mapped[str | None] = mapped_column(String(20))
    pause_strategy: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class OrderIntentRow(Base):
    __tablename__ = "order_intent"
    __table_args__ = (UniqueConstraint("tenant_id", "idempotency_key"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    strategy_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("strategy.id"))
    decision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("decision.id"))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    instrument: Mapped[str] = mapped_column(String(64))
    venue: Mapped[str] = mapped_column(String(16))
    environment: Mapped[str] = mapped_column(String(8))
    side: Mapped[str] = mapped_column(String(8))
    qty: Mapped[Decimal] = mapped_column(DecimalType)
    sl: Mapped[Decimal] = mapped_column(DecimalType)
    tp: Mapped[Decimal | None] = mapped_column(DecimalType)
    tags: Mapped[list[Any]] = mapped_column(JsonType, default=list)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class OrderRow(Base):
    """Immutable order header; lifecycle lives in append-only ``order_event`` rows."""

    __tablename__ = "orders"  # "order" is an SQL reserved word
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    intent_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("order_intent.id"))
    instrument: Mapped[str] = mapped_column(String(64))
    side: Mapped[str] = mapped_column(String(8))
    qty: Mapped[Decimal] = mapped_column(DecimalType)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class OrderEvent(Base):
    __tablename__ = "order_event"
    __table_args__ = (UniqueConstraint("order_id", "seq"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"))
    seq: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(16))
    venue_order_id: Mapped[str | None] = mapped_column(String(100))
    filled_qty: Mapped[Decimal] = mapped_column(DecimalType, default=Decimal(0))
    reject_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class FillRow(Base):
    __tablename__ = "fill"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    order_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("orders.id"))
    price: Mapped[Decimal] = mapped_column(DecimalType)
    qty: Mapped[Decimal] = mapped_column(DecimalType)
    fee: Mapped[Decimal] = mapped_column(DecimalType, default=Decimal(0))
    time: Mapped[datetime] = mapped_column(UtcDateTime)


class OutcomeRow(Base):
    __tablename__ = "outcome"
    __table_args__ = (UniqueConstraint("decision_id"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    decision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("decision.id"))
    result: Mapped[str] = mapped_column(String(12))
    r_multiple: Mapped[Decimal] = mapped_column(DecimalType)
    pnl: Mapped[Decimal] = mapped_column(DecimalType)
    mae: Mapped[Decimal | None] = mapped_column(DecimalType)
    mfe: Mapped[Decimal | None] = mapped_column(DecimalType)
    fees: Mapped[Decimal] = mapped_column(DecimalType, default=Decimal(0))
    closed_at: Mapped[datetime] = mapped_column(UtcDateTime)


class BaselineResultRow(Base):
    __tablename__ = "baseline_result"
    __table_args__ = (UniqueConstraint("decision_id"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    decision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("decision.id"))
    would_take: Mapped[bool] = mapped_column(Boolean)
    direction: Mapped[str | None] = mapped_column(String(8))
    size: Mapped[Decimal | None] = mapped_column(DecimalType)
    sl: Mapped[Decimal | None] = mapped_column(DecimalType)
    tp: Mapped[Decimal | None] = mapped_column(DecimalType)
    result: Mapped[str | None] = mapped_column(String(12))
    r_multiple: Mapped[Decimal | None] = mapped_column(DecimalType)
    pnl: Mapped[Decimal | None] = mapped_column(DecimalType)
    # what is needed to resolve the counterfactual later from the price path (Module 6)
    strategy_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("strategy.id"), index=True)
    instrument: Mapped[str | None] = mapped_column(String(64))
    timeframe: Mapped[str | None] = mapped_column(String(8))
    entry_price: Mapped[Decimal | None] = mapped_column(DecimalType)
    risk_amount: Mapped[Decimal | None] = mapped_column(DecimalType)
    opened_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    resolved_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    exit_price: Mapped[Decimal | None] = mapped_column(DecimalType)
    exit_reason: Mapped[str | None] = mapped_column(String(16))
    reasons: Mapped[list[Any]] = mapped_column(JsonType, default=list)


class RuleModuleRow(Base):
    """A user rule module version (FR-M5-03). Immutable: a new save is a new version."""

    __tablename__ = "rule_module"
    __table_args__ = (UniqueConstraint("tenant_id", "slug", "version"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    slug: Mapped[str] = mapped_column(String(64))
    version: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(Text)
    source_hash: Mapped[str] = mapped_column(String(64))
    author: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class CalibrationSnapshotRow(Base):
    """FR-M8-04: how well stated confidence matched realised win rate; ``status`` feeds the risk engine's auto gate."""

    __tablename__ = "calibration_snapshot"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    strategy_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("strategy.id"), index=True)
    status: Mapped[str] = mapped_column(String(20))
    samples: Mapped[int] = mapped_column(Integer)
    ece: Mapped[Decimal | None] = mapped_column(DecimalType)
    brier: Mapped[Decimal | None] = mapped_column(DecimalType)
    buckets: Mapped[list[Any]] = mapped_column(JsonType, default=list)
    config: Mapped[dict[str, Any]] = mapped_column(JsonType, default=dict)
    computed_at: Mapped[datetime] = mapped_column(UtcDateTime)


class TradeMemoryRow(Base):
    """FR-M8-03/10: one searchable SUMMARY per decision (structured tokens only - never raw third-party text)."""

    __tablename__ = "trade_memory"
    __table_args__ = (UniqueConstraint("decision_id"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    decision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("decision.id"))
    strategy_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("strategy.id"), index=True)
    instrument: Mapped[str] = mapped_column(String(64), index=True)
    summary: Mapped[str] = mapped_column(Text)
    embedding: Mapped[list[Any]] = mapped_column(JsonType, default=list)
    outcome: Mapped[str | None] = mapped_column(String(12))
    r_multiple: Mapped[Decimal | None] = mapped_column(DecimalType)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class LlmCacheRow(Base):
    """FR-M9-02: replay cache keyed by (prompt hash, model). Tenant-scoped: prompts contain tenant data."""

    __tablename__ = "llm_cache"
    __table_args__ = (UniqueConstraint("tenant_id", "prompt_hash", "model_id"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    prompt_hash: Mapped[str] = mapped_column(String(64))
    model_id: Mapped[str] = mapped_column(String(100))
    response: Mapped[dict[str, Any]] = mapped_column(JsonType)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class WeeklyReviewRow(Base):
    """FR-M8-06: a stored weekly review report; its skill proposal (if any) still needs a human."""

    __tablename__ = "weekly_review"
    __table_args__ = (UniqueConstraint("tenant_id", "strategy_id", "week_start"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    strategy_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("strategy.id"))
    week_start: Mapped[datetime] = mapped_column(UtcDateTime)
    report: Mapped[dict[str, Any]] = mapped_column(JsonType)
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("skill_diff_proposal.id"))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class LlmUsage(Base):
    __tablename__ = "llm_usage"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    decision_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("decision.id"))
    run_id: Mapped[str | None] = mapped_column(String(64))
    agent: Mapped[str] = mapped_column(String(32))
    model_id: Mapped[str] = mapped_column(String(100))
    prompt_version: Mapped[str | None] = mapped_column(String(64))
    input_tokens: Mapped[int] = mapped_column(Integer)
    output_tokens: Mapped[int] = mapped_column(Integer)
    cost_usd: Mapped[Decimal | None] = mapped_column(DecimalType)  # NULL == "unpriced"
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class AuditLogRow(Base):
    __tablename__ = "audit_log"
    __table_args__ = (UniqueConstraint("tenant_id", "seq"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    seq: Mapped[int] = mapped_column(BigInteger)
    ts: Mapped[datetime] = mapped_column(UtcDateTime)
    actor: Mapped[str] = mapped_column(String(200))
    action: Mapped[str] = mapped_column(String(100))
    target: Mapped[str] = mapped_column(String(300))
    before: Mapped[dict[str, Any] | None] = mapped_column(JsonType)
    after: Mapped[dict[str, Any] | None] = mapped_column(JsonType)
    correlation_id: Mapped[str | None] = mapped_column(String(64))
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64))


class NotificationPrefRow(Base):
    """FR-M12-01: per-tenant, per-event notification preferences (absent row = the safe default)."""

    __tablename__ = "notification_pref"
    __table_args__ = (UniqueConstraint("tenant_id", "event_type"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    event_type: Mapped[str] = mapped_column(String(40))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    channels: Mapped[list[Any]] = mapped_column(JsonType, default=list)
    mask_amounts: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime)


class NotificationLogRow(Base):
    """Every delivery attempt, so a failing channel is visible instead of silent (FR-M12-05 spirit)."""

    __tablename__ = "notification_log"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    event_type: Mapped[str] = mapped_column(String(40))
    channel: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(8))  # ok | failed
    error: Mapped[str | None] = mapped_column(String(300))
    title: Mapped[str] = mapped_column(String(120))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class ApprovalLinkRow(Base):
    """FR-M12-03: single-use, expiring approve/reject links. Only a hash of the nonce is stored."""

    __tablename__ = "approval_link"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    decision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("decision.id"), index=True)
    action: Mapped[str] = mapped_column(String(8))
    nonce_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime)
    used_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class PushSubscriptionRow(Base):
    __tablename__ = "push_subscription"
    __table_args__ = (UniqueConstraint("tenant_id", "endpoint"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    endpoint: Mapped[str] = mapped_column(String(1000))
    p256dh: Mapped[str] = mapped_column(String(200))
    auth: Mapped[str] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class JobRunRow(Base):
    """FR-M12-06: one row per scheduled-job run; the dashboard shows the last run and the next due time."""

    __tablename__ = "job_run"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    job: Mapped[str] = mapped_column(String(40), index=True)
    status: Mapped[str] = mapped_column(String(8))  # running | ok | failed
    detail: Mapped[str | None] = mapped_column(String(500))
    started_at: Mapped[datetime] = mapped_column(UtcDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class DecisionActionRow(Base):
    """A person's answer to a decision that was waiting for confirmation (the decision itself is append-only)."""

    __tablename__ = "decision_action"
    __table_args__ = (UniqueConstraint("tenant_id", "decision_id"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    decision_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("decision.id"))
    action: Mapped[str] = mapped_column(String(10))  # approved | rejected
    actor: Mapped[str] = mapped_column(String(200))
    detail: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)


class BacktestRunRow(Base):
    """A replay/backtest request and its stored report (FR-M9-01)."""

    __tablename__ = "backtest_run"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    strategy_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("strategy.id"))
    status: Mapped[str] = mapped_column(String(10))  # running | done | failed
    params: Mapped[dict[str, Any]] = mapped_column(JsonType)
    report: Mapped[dict[str, Any] | None] = mapped_column(JsonType)
    error: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class AuthSessionRow(Base):
    """A login session. Only a hash of the bearer token is stored; revoking sets ``revoked_at``."""

    __tablename__ = "auth_session"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("app_user.id"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    mfa_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    # FR-M11-10: a support session is read-only, names the operator, and dies with the consent that created it
    impersonated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    grant_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class LegalAcceptanceRow(Base):
    """FR-M11-08: who accepted which version of which document, when. Append-only evidence."""

    __tablename__ = "legal_acceptance"
    __table_args__ = (UniqueConstraint("tenant_id", "user_id", "document", "version"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    document: Mapped[str] = mapped_column(String(40))  # terms | risk_disclosure | privacy
    version: Mapped[str] = mapped_column(String(20))
    accepted_at: Mapped[datetime] = mapped_column(UtcDateTime)
    jurisdiction: Mapped[str | None] = mapped_column(String(8))


class ComplianceProfileRow(Base):
    """FR-M11-08: the tenant's declared jurisdiction and any region-flag overrides granted by an operator."""

    __tablename__ = "compliance_profile"
    __table_args__ = (UniqueConstraint("tenant_id"),)
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    jurisdiction: Mapped[str] = mapped_column(String(8))
    declared_by: Mapped[str] = mapped_column(String(200))
    declared_at: Mapped[datetime] = mapped_column(UtcDateTime)
    overrides: Mapped[dict[str, Any]] = mapped_column(JsonType, default=dict)


class ImpersonationGrantRow(Base):
    """FR-M11-10: a tenant's consent for a named operator to act as them for a limited time."""

    __tablename__ = "impersonation_grant"
    id: Mapped[uuid.UUID] = _id()
    tenant_id: Mapped[uuid.UUID] = _tenant()
    operator_id: Mapped[uuid.UUID] = mapped_column(Uuid)  # the admin user who may use this consent
    reason: Mapped[str] = mapped_column(String(300))
    granted_by: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime)
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


# Tables that must never be updated or deleted (DB triggers enforce this).
APPEND_ONLY: tuple[str, ...] = (
    "decision",
    "agent_report",
    "risk_decision",
    "order_intent",
    "orders",
    "order_event",
    "fill",
    "audit_log",
    "trigger_status_history",
    "skill_version",
    "rule_module",
    "legal_acceptance",
)

# Every table except these two carries tenant_id and RLS.
TENANT_EXEMPT: frozenset[str] = frozenset({"tenant", "instrument"})
