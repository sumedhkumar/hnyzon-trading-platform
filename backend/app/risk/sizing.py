"""Position sizing and price/size rounding (FR-M6-01). Pure ``Decimal`` math; sizes ALWAYS round down.

    loss_per_unit = stop_distance / tick_size * tick_value      (account-currency loss of one unit at the stop)
    size          = risk_amount / loss_per_unit, rounded DOWN to the venue lot step

``tick_value`` is the account-currency value of one tick for ONE unit of the venue's order quantity, so the
formula is identical for MT5 lots, Dhan shares/lots and Bybit coin quantity (see instruments.yaml).
"""

from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from app.core.models import InstrumentSpec


def floor_to(value: Decimal, step: Decimal) -> Decimal:
    """Round DOWN to a multiple of ``step`` (step > 0)."""
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def ceil_to(value: Decimal, step: Decimal) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_CEILING) * step


def loss_per_unit(stop_distance: Decimal, spec: InstrumentSpec) -> Decimal:
    return stop_distance / spec.tick_size * spec.tick_value


def raw_size(risk_amount: Decimal, per_unit_loss: Decimal) -> Decimal:
    if per_unit_loss <= 0:
        return Decimal(0)
    return risk_amount / per_unit_loss


def quantize_size(size: Decimal, spec: InstrumentSpec) -> Decimal:
    """Round down to the lot step and clamp to the venue maximum. Returns 0 when below the minimum."""
    stepped = floor_to(size, spec.lot_step)
    if stepped > spec.max_qty:
        stepped = floor_to(spec.max_qty, spec.lot_step)
    if stepped < spec.min_qty:
        return Decimal(0)
    return stepped
