"""Shared enumerations (PRD sections 4, 5, 8)."""

from __future__ import annotations

from enum import StrEnum


class Environment(StrEnum):
    """Environment badge shown on every screen (FR-M10-07)."""

    PAPER = "PAPER"
    DEMO = "DEMO"
    LIVE = "LIVE"


class Provenance(StrEnum):
    """FR-M1-04: measured data vs model inference."""

    LIVE = "live"
    MODEL_REASONING = "model_reasoning"


class Side(StrEnum):
    BUY = "buy"
    SELL = "sell"


class Venue(StrEnum):
    MT5 = "mt5"
    DHAN = "dhan"
    BYBIT = "bybit"
    PAPER = "paper"
    YFINANCE = "yfinance"


class MarketType(StrEnum):
    FOREX = "forex"
    METAL = "metal"
    EQUITY = "equity"
    FUTURES = "futures"
    OPTIONS = "options"
    CRYPTO_SPOT = "crypto_spot"
    CRYPTO_PERP = "crypto_perp"


class OrderState(StrEnum):
    """FR-M7-07 order lifecycle."""

    CREATED = "created"
    SENT = "sent"
    ACKED = "acked"
    PARTIAL = "partial"
    FILLED = "filled"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class RiskAction(StrEnum):
    APPROVE = "approve"
    REDUCE = "reduce"
    VETO = "veto"


class TradeProfile(StrEnum):
    SCALP = "scalp"
    INTRADAY = "intraday"
    SWING = "swing"
    POSITIONAL = "positional"


class TriggerMode(StrEnum):
    """FR-M2-07."""

    AI_FILTER = "ai_filter"
    RULES_ONLY = "rules_only"
    SHADOW = "shadow"


class TriggerSource(StrEnum):
    MANUAL = "manual"
    WEBHOOK = "webhook"
    CRON = "cron"
    RULE = "rule"
    SCANNER = "scanner"


class TriggerStatus(StrEnum):
    """FR-M2-09 inbox statuses."""

    RECEIVED = "received"
    DEDUPED = "deduped"
    QUEUED = "queued"
    PROCESSING = "processing"
    JUDGED = "judged"
    BLOCKED = "blocked"
    EXECUTED = "executed"


class StrategyState(StrEnum):
    DRAFT = "draft"
    PAPER = "paper"
    LIVE = "live"
    PAUSED = "paused"


class CalibrationStatus(StrEnum):
    NOT_CALIBRATED = "not_calibrated"
    CALIBRATED = "calibrated"


class OutcomeResult(StrEnum):
    WIN = "win"
    LOSS = "loss"
    BREAKEVEN = "breakeven"
