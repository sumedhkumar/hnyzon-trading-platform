from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.core.clock import FakeClock, SequentialIdGenerator, SystemClock, UuidGenerator, uuid7
from app.core.config import Settings, load_settings
from app.core.enums import Environment, Venue
from app.core.errors import ConfigError, UnknownInstrumentError
from app.core.instruments import InstrumentMaster


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    for k in list(os.environ):
        if k.startswith("HNYZON_"):
            monkeypatch.delenv(k)


def test_defaults_are_safe() -> None:
    s = load_settings()
    assert s.environment is Environment.PAPER
    assert s.live_execution_enabled is False
    assert s.single_tenant is True


def test_live_environment_refused_without_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HNYZON_ENVIRONMENT", "LIVE")
    with pytest.raises(ConfigError, match="LIVE refused"):
        load_settings()
    monkeypatch.setenv("HNYZON_LIVE_EXECUTION_ENABLED", "true")
    with pytest.raises(
        ConfigError, match="AUTH_MODE=none is refused"
    ):  # real money also needs a login
        load_settings()
    monkeypatch.setenv("HNYZON_AUTH_MODE", "local")
    assert load_settings().environment is Environment.LIVE


def test_precedence_file_lt_env_lt_init(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    f = tmp_path / "c.yaml"
    f.write_text("log_level: WARNING\ndefault_tenant_name: from_file\n")
    monkeypatch.setenv("HNYZON_CONFIG_FILE", str(f))
    s = load_settings()
    assert (s.log_level, s.default_tenant_name) == ("WARNING", "from_file")
    monkeypatch.setenv("HNYZON_LOG_LEVEL", "debug")
    assert load_settings().log_level == "DEBUG"
    assert load_settings(log_level="ERROR").log_level == "ERROR"
    assert load_settings().default_tenant_name == "from_file"


def test_toml_file_and_missing_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    f = tmp_path / "c.toml"
    f.write_text('log_level = "ERROR"\n')
    monkeypatch.setenv("HNYZON_CONFIG_FILE", str(f))
    assert load_settings().log_level == "ERROR"
    monkeypatch.setenv("HNYZON_CONFIG_FILE", str(tmp_path / "nope.yaml"))
    with pytest.raises(ConfigError):
        load_settings()


def test_invalid_log_level() -> None:
    with pytest.raises(ConfigError):
        load_settings(log_level="loud")


def test_settings_frozen() -> None:
    with pytest.raises(ValueError):
        Settings().environment = Environment.DEMO  # type: ignore[misc]


def test_fake_clock_and_ids() -> None:
    c = FakeClock()
    t = c.now()
    assert c.advance(minutes=5) == t + timedelta(minutes=5)
    c.set(datetime(2026, 2, 1, tzinfo=UTC))
    assert c.now().month == 2
    with pytest.raises(ValueError):
        c.set(datetime(2026, 2, 1))
    with pytest.raises(ValueError):
        FakeClock(datetime(2026, 1, 1))
    assert SystemClock().now().tzinfo is not None
    g = SequentialIdGenerator()
    assert g.new_id() != g.new_id()


def test_uuid7_is_time_ordered_and_versioned() -> None:
    ids = [uuid7() for _ in range(50)]
    assert all(i.version == 7 for i in ids)
    assert UuidGenerator().new_id().version == 7
    assert [i.int >> 80 for i in ids] == sorted(i.int >> 80 for i in ids)


def test_instrument_master_round_trip() -> None:
    m = InstrumentMaster.from_yaml()
    for spec in m.all_specs():
        assert m.to_canonical(spec.venue, spec.venue_symbol) == spec.canonical
        assert m.resolve(spec.canonical, spec.venue) == spec
    assert {Venue.MT5, Venue.DHAN, Venue.BYBIT} <= {s.venue for s in m.all_specs()}
    assert m.venues_for("XAUUSD") == [Venue.MT5]
    assert "NSE:RELIANCE" in m.canonical_symbols()


def test_unknown_instrument_fails_closed() -> None:
    m = InstrumentMaster.from_yaml()
    with pytest.raises(UnknownInstrumentError) as e:
        m.resolve("DOGEUSD", Venue.BYBIT)
    assert e.value.missing_input
    with pytest.raises(UnknownInstrumentError):
        m.resolve("XAUUSD", Venue.BYBIT)
    with pytest.raises(UnknownInstrumentError):
        m.to_canonical(Venue.MT5, "NOPE")


def test_duplicates_rejected() -> None:
    m = InstrumentMaster.from_yaml()
    s = m.all_specs()[0]
    with pytest.raises(ValueError, match="duplicate"):
        InstrumentMaster([s, s])
    with pytest.raises(ValueError, match="duplicate venue symbol"):
        InstrumentMaster([s, s.model_copy(update={"canonical": "OTHER"})])


def test_decimals_are_exact() -> None:
    from decimal import Decimal

    s = InstrumentMaster.from_yaml().resolve("EURUSD", Venue.MT5)
    assert s.tick_size == Decimal("0.00001")
