"""Token pricing (FR-M3-08). Unknown model => ``None`` ("unpriced"), NEVER zero.

Prices are USD per million tokens as published by Anthropic (cached 2026-10-06). Operators can override or extend the
table (new models, negotiated rates, self-hosted models at a known cost). Cache reads are billed at a fraction of input.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

D = Decimal
MILLION = D(1_000_000)


@dataclass(frozen=True)
class Price:
    input_per_mtok: Decimal
    output_per_mtok: Decimal
    cache_read_per_mtok: Decimal | None = None  # None => billed as normal input
    cache_write_multiplier: Decimal = D("1.25")


DEFAULT_PRICES: dict[str, Price] = {
    "claude-fable-5-1": Price(D(10), D(50), D("1")),
    "claude-fable-5": Price(D(10), D(50), D("1")),
    "claude-opus-5-5": Price(D(4), D(20), D("0.4")),
    "claude-opus-5": Price(D(5), D(25), D("0.5")),
    "claude-opus-4-8": Price(D(5), D(25), D("0.5")),
    "claude-sonnet-5-5": Price(D(2), D(10), D("0.2")),
    "claude-sonnet-5": Price(D(2), D(10), D("0.2")),
    "claude-sonnet-4-6": Price(D(3), D(15), D("0.3")),
    "claude-haiku-5-5": Price(D("0.10"), D("0.50"), D("0.01")),
    "claude-haiku-4-5": Price(D(1), D(5), D("0.1")),
}


class PriceTable:
    def __init__(self, prices: dict[str, Price] | None = None) -> None:
        self._prices = dict(DEFAULT_PRICES if prices is None else prices)

    def set(self, model_id: str, price: Price) -> None:
        self._prices[model_id] = price

    def known(self, model_id: str) -> bool:
        return model_id in self._prices

    def cost(
        self,
        model_id: str,
        input_tokens: int,
        output_tokens: int,
        *,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> Decimal | None:
        """USD for one call, or None when the model has no known price. ``input_tokens`` excludes cache tokens."""
        price = self._prices.get(model_id)
        if price is None:
            return None
        cache_read_rate = (
            price.cache_read_per_mtok
            if price.cache_read_per_mtok is not None
            else price.input_per_mtok
        )
        total = (
            D(input_tokens) * price.input_per_mtok
            + D(output_tokens) * price.output_per_mtok
            + D(cache_read_tokens) * cache_read_rate
            + D(cache_write_tokens) * price.input_per_mtok * price.cache_write_multiplier
        )
        return total / MILLION
