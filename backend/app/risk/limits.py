"""Risk limits (FR-M6-03/04/05/06/07/08/09/11/12). Percent values are plain percents: ``1`` == 1 %.

``SYSTEM_HARD_CAP_RISK_PCT`` is not overridable by any user or tenant setting: ``RiskLimits`` refuses to
construct with a larger ``risk_pct`` or ``user_max_risk_pct``.
"""

from __future__ import annotations

from datetime import time
from decimal import Decimal

from pydantic import Field, model_validator

from app.core.models.base import FrozenModel

SYSTEM_HARD_CAP_RISK_PCT = Decimal(2)
D = Decimal


class RiskLimits(FrozenModel):
    # --- sizing (FR-M6-01/03) ---
    risk_pct: Decimal = Field(default=D(1), gt=0)
    user_max_risk_pct: Decimal = Field(default=D(2), gt=0)
    # --- loss caps (FR-M6-04) ---
    daily_loss_cap_pct: Decimal = Field(default=D(3), gt=0)
    weekly_loss_cap_pct: Decimal = Field(default=D(6), gt=0)
    max_drawdown_cap_pct: Decimal = Field(default=D(10), gt=0)
    # --- exposure (FR-M6-05) ---
    max_open_positions: int = Field(default=3, ge=0)
    max_positions_per_instrument: int = Field(default=1, ge=0)
    max_positions_per_direction: int = Field(default=2, ge=0)
    correlation_groups: tuple[tuple[str, ...], ...] = ()
    max_positions_per_correlation_group: int = Field(default=1, ge=0)
    # --- vetoes (FR-M6-06) ---
    allowed_instruments: tuple[str, ...] = ()  # fail closed: empty => nothing may trade
    allowed_sessions: tuple[str, ...] = ()  # empty => any session
    allow_opposite_position: bool = False
    min_stop_spread_multiple: Decimal = Field(default=D(3), ge=0)
    max_account_age_seconds: int = Field(default=120, gt=0)
    # --- reductions (FR-M6-07) ---
    reduce_factor: Decimal = Field(default=D("0.5"), gt=0, le=1)
    reduce_loss_streak: int = Field(default=3, ge=1)
    reduce_budget_used_pct: Decimal = Field(default=D(50), gt=0, le=100)
    # --- automation gates (FR-M6-08/09) ---
    news_blackout_auto: bool = True
    confidence_floor: int = Field(default=65, ge=0, le=100)
    allow_auto_rules_only: bool = False
    live_execution_enabled: bool = False
    # --- runaway protection (PRD section 10) ---
    max_orders_per_minute: int = Field(default=5, ge=0)
    # --- crypto / derivatives (FR-M6-11) ---
    max_leverage: Decimal = Field(default=D(10), gt=0)
    account_leverage: Decimal = Field(default=D(10), gt=0)  # leverage configured on the venue
    liquidation_buffer_pct: Decimal = Field(
        default=D(20), ge=0, lt=100
    )  # share of liq distance kept free
    maintenance_margin_rate: Decimal = Field(default=D("0.005"), ge=0, lt=1)
    # --- India (FR-M6-12) ---
    allowed_product_types: tuple[str, ...] = ("MIS", "CNC", "NRML")
    mis_entry_cutoff_ist: time = time(
        15, 0
    )  # no new MIS entries after this IST time (square-off later)
    allow_naked_options: bool = False
    circuit_buffer_pct: Decimal = Field(default=D("0.5"), ge=0)

    @model_validator(mode="after")
    def _caps(self) -> RiskLimits:
        if self.user_max_risk_pct > SYSTEM_HARD_CAP_RISK_PCT:
            raise ValueError(
                f"user_max_risk_pct {self.user_max_risk_pct} exceeds the system hard cap "
                f"{SYSTEM_HARD_CAP_RISK_PCT}%"
            )
        if self.risk_pct > self.user_max_risk_pct:
            raise ValueError(
                f"risk_pct {self.risk_pct} exceeds user_max_risk_pct {self.user_max_risk_pct}"
            )
        if self.daily_loss_cap_pct > self.weekly_loss_cap_pct:
            raise ValueError("daily_loss_cap_pct cannot exceed weekly_loss_cap_pct")
        if self.weekly_loss_cap_pct > self.max_drawdown_cap_pct:
            raise ValueError("weekly_loss_cap_pct cannot exceed max_drawdown_cap_pct")
        return self

    def effective_risk_pct(self) -> Decimal:
        """Never above the user's own max nor the system hard cap (belt and braces: validated above)."""
        return min(self.risk_pct, self.user_max_risk_pct, SYSTEM_HARD_CAP_RISK_PCT)
