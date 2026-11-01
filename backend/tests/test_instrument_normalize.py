"""External symbol spellings -> canonical (used by webhook normalisation, FR-M2-03)."""

from __future__ import annotations

import pytest

from app.core.enums import MarketType
from app.core.errors import UnknownInstrumentError
from app.core.instruments import InstrumentMaster, InstrumentMeta

M = InstrumentMaster.from_yaml()


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("XAUUSD", "XAUUSD"),
        ("OANDA:XAUUSD", "XAUUSD"),
        ("oanda:xauusd", "XAUUSD"),
        ("GOLD", "XAUUSD"),
        ("XAUUSDm", "XAUUSD"),
        ("XAUUSD.pro", "XAUUSD"),
        ("EUR/USD", "EURUSD"),
        ("FX:EURUSD", "EURUSD"),
        ("BYBIT:BTCUSDT.P", "BTCUSDT"),
        ("BINANCE:BTCUSDT", "BTCUSDT"),
        ("btcusdt.p", "BTCUSDT"),
        ("ETHUSD", "ETHUSDT"),
        ("NSE:RELIANCE", "NSE:RELIANCE"),
        ("RELIANCE", "NSE:RELIANCE"),
        ("RELIANCE.NS", "NSE:RELIANCE"),
        ("NIFTY1!", "NSE:NIFTY-FUT"),
        ("  XAUUSD  ", "XAUUSD"),
    ],
)
def test_normalize(raw: str, canonical: str) -> None:
    assert M.normalize(raw) == canonical


@pytest.mark.parametrize("raw", ["", "   ", "DOGEUSD", "OANDA:FOOBAR", "NSE:UNKNOWNCO", "XAU"])
def test_unknown_symbols_fail_closed(raw: str) -> None:
    with pytest.raises(UnknownInstrumentError) as exc:
        M.normalize(raw)
    assert exc.value.missing_input


def test_normalize_is_idempotent_on_every_canonical_symbol() -> None:
    for c in M.canonical_symbols():
        assert M.normalize(c) == c
        assert M.normalize(M.normalize(c)) == c


def test_metadata_available() -> None:
    meta = M.meta("XAUUSD")
    assert meta.currencies == ("USD",) and "gold price" in meta.news_keywords
    assert M.meta("EURUSD").currencies == ("EUR", "USD")
    with pytest.raises(UnknownInstrumentError):
        M.meta("NOPE")


def test_conflicting_aliases_rejected() -> None:
    specs = M.all_specs()
    a = InstrumentMeta("XAUUSD", MarketType.METAL, aliases=("SHINY",))
    b = InstrumentMeta("EURUSD", MarketType.FOREX, aliases=("SHINY",))
    with pytest.raises(ValueError, match="alias"):
        InstrumentMaster(specs, [a, b])
