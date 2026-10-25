from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict


def _require_aware(v: datetime) -> datetime:
    if v.tzinfo is None or v.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return v.astimezone(UTC)


def _non_negative(v: Decimal) -> Decimal:
    if not v.is_finite() or v < 0:
        raise ValueError("must be a finite, non-negative Decimal")
    return v


def _positive(v: Decimal) -> Decimal:
    if not v.is_finite() or v <= 0:
        raise ValueError("must be a finite, positive Decimal")
    return v


def _finite(v: Decimal) -> Decimal:
    if not v.is_finite():
        raise ValueError("must be finite")
    return v


UtcDatetime = Annotated[datetime, AfterValidator(_require_aware)]
Money = Annotated[Decimal, AfterValidator(_finite)]
NonNegDecimal = Annotated[Decimal, AfterValidator(_non_negative)]
PosDecimal = Annotated[Decimal, AfterValidator(_positive)]


class FrozenModel(BaseModel):
    """Immutable, strict-by-default base for all domain contracts."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)
