"""Instrument master (FR-M1-02): canonical symbol <-> venue symbol + contract specs.

Unknown symbols raise UnknownInstrumentError (fail closed: no trade on an unmapped instrument).
Symbol-normalisation idea cited from reference-repos/tradingagents/tradingagents/dataflows/symbol_utils.py
(re-implemented, not copied).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from app.core.enums import MarketType, Venue
from app.core.errors import UnknownInstrumentError
from app.core.models import InstrumentSpec

DEFAULT_SEED = Path(__file__).parent / "data" / "instruments.yaml"

# Exchange / broker prefixes that TradingView and others put in front of a ticker (OANDA:XAUUSD).
# NSE/BSE prefixes are part of our canonical names and are therefore NOT stripped.
_STRIP_PREFIXES = frozenset(
    {
        "OANDA", "FX", "FX_IDC", "FOREXCOM", "CAPITALCOM", "PEPPERSTONE", "ICMARKETS", "VANTAGE",
        "TVC", "SAXO", "EIGHTCAP", "BYBIT", "BINANCE", "BITSTAMP", "COINBASE", "OKX", "CRYPTO",
        "COMEX", "MCX",
    }
)  # fmt: skip
# Trailing broker decorations seen on MT5 symbols (XAUUSD.m, XAUUSDm, XAUUSD.pro, EURUSD#).
_BROKER_SUFFIX = re.compile(r"(\.(M|R|RAW|PRO|ECN|STD|C)|[MC#]|\.)$")


@dataclass(frozen=True)
class InstrumentMeta:
    """Venue-independent facts about an instrument."""

    canonical: str
    market_type: MarketType
    aliases: tuple[str, ...] = ()
    news_keywords: tuple[str, ...] = ()
    currencies: tuple[str, ...] = ()


class InstrumentMaster:
    def __init__(
        self, specs: Iterable[InstrumentSpec], metas: Iterable[InstrumentMeta] = ()
    ) -> None:
        self._by_canonical: dict[tuple[str, Venue], InstrumentSpec] = {}
        self._by_venue_symbol: dict[tuple[Venue, str], InstrumentSpec] = {}
        for spec in specs:
            key = (spec.canonical, spec.venue)
            if key in self._by_canonical:
                raise ValueError(f"duplicate instrument {key}")
            vkey = (spec.venue, spec.venue_symbol)
            if vkey in self._by_venue_symbol:
                raise ValueError(f"duplicate venue symbol {vkey}")
            self._by_canonical[key] = spec
            self._by_venue_symbol[vkey] = spec
        self._meta: dict[str, InstrumentMeta] = {m.canonical: m for m in metas}
        self._alias: dict[str, str] = {}
        for canonical in {c for (c, _) in self._by_canonical}:
            self._alias[canonical.upper()] = canonical
        for meta in self._meta.values():
            for alias in meta.aliases:
                existing = self._alias.get(alias.upper())
                if existing is not None and existing != meta.canonical:
                    raise ValueError(
                        f"alias {alias!r} maps to both {existing} and {meta.canonical}"
                    )
                self._alias[alias.upper()] = meta.canonical

    @classmethod
    def from_yaml(cls, path: Path = DEFAULT_SEED) -> InstrumentMaster:
        data: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
        specs: list[InstrumentSpec] = []
        metas: list[InstrumentMeta] = []
        for item in data["instruments"]:
            market_type = MarketType(item["market_type"])
            metas.append(
                InstrumentMeta(
                    canonical=item["canonical"],
                    market_type=market_type,
                    aliases=tuple(item.get("aliases", ())),
                    news_keywords=tuple(item.get("news_keywords", ())),
                    currencies=tuple(item.get("currencies", ())),
                )
            )
            for v in item["venues"]:
                specs.append(
                    InstrumentSpec(
                        canonical=item["canonical"],
                        market_type=market_type,
                        **{**v, "product_types": tuple(v.get("product_types", ()))},
                    )
                )
        return cls(specs, metas)

    def resolve(self, canonical: str, venue: Venue | str) -> InstrumentSpec:
        key = (canonical, Venue(venue))
        try:
            return self._by_canonical[key]
        except KeyError:
            raise UnknownInstrumentError(
                f"instrument {canonical!r} is not mapped for venue {Venue(venue).value!r}",
                missing_input=f"instrument_master:{canonical}@{Venue(venue).value}",
            ) from None

    def to_canonical(self, venue: Venue | str, venue_symbol: str) -> str:
        try:
            return self._by_venue_symbol[(Venue(venue), venue_symbol)].canonical
        except KeyError:
            raise UnknownInstrumentError(
                f"venue symbol {venue_symbol!r} is not mapped for venue {Venue(venue).value!r}",
                missing_input=f"instrument_master:{Venue(venue).value}:{venue_symbol}",
            ) from None

    def normalize(self, raw: str) -> str:
        """Map any external spelling (``OANDA:XAUUSD``, ``BTCUSDT.P``, ``XAUUSDm``) to canonical.

        Fails closed with UnknownInstrumentError rather than guessing.
        """
        text = raw.strip().upper()
        if not text:
            raise UnknownInstrumentError("empty symbol", missing_input="symbol")
        if ":" in text:
            prefix, _, rest = text.partition(":")
            if prefix in _STRIP_PREFIXES:
                text = rest
        for candidate in self._candidates(text):
            hit = self._alias.get(candidate)
            if hit is not None:
                return hit
        raise UnknownInstrumentError(
            f"symbol {raw!r} does not map to any known instrument",
            missing_input=f"instrument_master:{raw}",
        )

    @staticmethod
    def _candidates(text: str) -> Iterable[str]:
        seen: list[str] = []
        queue = [text, f"NSE:{text}"]
        for item in queue:
            if item in seen:
                continue
            seen.append(item)
            yield item
            stripped = _BROKER_SUFFIX.sub("", item)
            if stripped and stripped != item:
                queue.append(stripped)
            if item.endswith(".P"):
                queue.append(item[:-2])

    def meta(self, canonical: str) -> InstrumentMeta:
        try:
            return self._meta[canonical]
        except KeyError:
            raise UnknownInstrumentError(
                f"no metadata for instrument {canonical!r}",
                missing_input=f"instrument_master:{canonical}",
            ) from None

    def venues_for(self, canonical: str) -> list[Venue]:
        return sorted(v for (c, v) in self._by_canonical if c == canonical)

    def canonical_symbols(self) -> list[str]:
        return sorted({c for (c, _) in self._by_canonical})

    def all_specs(self) -> list[InstrumentSpec]:
        return list(self._by_canonical.values())
