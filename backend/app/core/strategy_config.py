"""Strategy ``config`` JSON, validated (closes the Module 1/2 gap "config keys are read defensively, not validated").

Unknown keys are REJECTED, not ignored: a misspelt ``judge_fallbak`` silently falling back to a default is how a safety
setting stops working. ``StrategyConfig.parse`` returns the typed model or raises ``ConfigError`` listing every problem.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from pydantic import ConfigDict, Field, ValidationError, field_validator

from app.core.enums import Venue
from app.core.errors import ConfigError
from app.core.models.base import FrozenModel

ANALYSTS = ("technical", "sentiment", "chart", "macro")


class BudgetConfig(FrozenModel):
    max_triggers_per_hour: int = Field(default=30, ge=1)
    max_llm_usd_per_day: Decimal = Field(default=Decimal("5.00"), ge=0)
    on_exceed: Literal["queue", "bypass"] = "queue"


class AgentsConfig(FrozenModel):
    roster: tuple[str, ...] = ANALYSTS
    judge_fallback: Literal["skip", "rules_only"] = "skip"
    news_limit: int = Field(default=12, ge=0, le=50)
    recall_k: int = Field(default=5, ge=0, le=20)
    debate: bool = False  # FR-M3-13 bull/bear debate (swing/positional only; P2, recorded as deferred if unused)

    @field_validator("roster")
    @classmethod
    def _roster(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        unknown = [a for a in v if a not in ANALYSTS]
        if unknown:
            raise ValueError(f"unknown analyst(s) {unknown}; choose from {list(ANALYSTS)}")
        if not v:
            raise ValueError("the roster cannot be empty")
        if len(set(v)) != len(v):
            raise ValueError("the roster lists an analyst twice")
        return v


class StrategyConfig(FrozenModel):
    data_venue: Venue = Venue.MT5  # whose instrument specs / market hours the snapshot uses
    broker_key: str | None = (
        None  # which linked broker account trades this strategy (None: analysis only)
    )
    execution_mode: Literal["manual", "auto"] = "manual"  # manual => a person confirms every order
    product_type: str | None = None  # Dhan MIS / CNC / NRML
    rule: str | None = None  # slug of a sandboxed rule module that signals on bar close (FR-M5-03)
    process_when_market_closed: bool = False
    single_flight: Literal["queue", "coalesce"] = "queue"
    budget: BudgetConfig = BudgetConfig()
    agents: AgentsConfig = AgentsConfig()

    model_config = ConfigDict(frozen=True, extra="forbid")

    @classmethod
    def parse(cls, raw: dict[str, Any] | None) -> StrategyConfig:
        try:
            return cls.model_validate(raw or {})
        except ValidationError as exc:
            problems = "; ".join(
                f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()[:6]
            )
            raise ConfigError(
                f"invalid strategy config - {problems}", missing_input="strategy_config"
            ) from None
