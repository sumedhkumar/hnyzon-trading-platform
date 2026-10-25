"""Venue -> provider lookup with execution-grade metadata (principle 5: providers are plug-ins)."""

from __future__ import annotations

from app.core.enums import Venue
from app.core.interfaces import MarketDataProvider
from app.data.errors import ProviderConfigError


class ProviderRegistry:
    def __init__(self) -> None:
        self._providers: dict[Venue, MarketDataProvider] = {}

    def register(self, venue: Venue, provider: MarketDataProvider) -> None:
        if venue in self._providers:
            raise ValueError(f"provider for {venue.value} already registered")
        self._providers[venue] = provider

    def get(self, venue: Venue) -> MarketDataProvider:
        try:
            return self._providers[venue]
        except KeyError:
            raise ProviderConfigError(
                f"no market-data provider registered for venue {venue.value!r}",
                missing_input=f"provider:{venue.value}",
            ) from None

    def execution_grade(self, venue: Venue) -> bool:
        """Unknown or unlabelled providers are NOT execution grade (fail closed)."""
        provider = self._providers.get(venue)
        return bool(getattr(provider, "execution_grade", False))

    def venues(self) -> list[Venue]:
        return sorted(self._providers)
