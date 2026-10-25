from __future__ import annotations

from decimal import Decimal

from app.core.enums import MarketType, Venue
from app.core.models.base import FrozenModel, NonNegDecimal, PosDecimal


class InstrumentSpec(FrozenModel):
    """Venue-specific contract rules used by sizing (FR-M6-01)."""

    canonical: str
    venue: Venue
    venue_symbol: str
    market_type: MarketType
    tick_size: PosDecimal
    tick_value: PosDecimal  # account-currency value of one tick per 1 unit/lot
    lot_step: PosDecimal
    min_qty: PosDecimal
    max_qty: PosDecimal
    contract_multiplier: PosDecimal = Decimal(1)
    margin_per_unit: NonNegDecimal | None = None
    max_leverage: PosDecimal | None = None
    hours_calendar: str = "24x7"
    currency: str = "USD"
    product_types: tuple[str, ...] = ()  # Dhan: MIS / CNC / NRML
