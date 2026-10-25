"""Optional broker capability: how a position that left the venue actually ended (for outcome sync)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol, runtime_checkable


@dataclass(frozen=True)
class CloseInfo:
    price: Decimal
    pnl: Decimal  # gross of fees
    fees: Decimal
    reason: str
    closed_at: datetime
    mae: Decimal | None = None
    mfe: Decimal | None = None


@runtime_checkable
class HistorySource(Protocol):
    async def close_info(
        self, venue_position_id: str, since: datetime | None = None
    ) -> CloseInfo | None:
        """How the position ended; ``since`` (its open time) separates it from earlier positions in the same symbol."""
        ...
