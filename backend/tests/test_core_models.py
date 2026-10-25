"""FR-M1-03/04, M3-05, M6, M7: domain contracts round-trip and enforce invariants."""

from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from app.core.enums import RiskAction
from app.core.models import Candle, OrderIntent, RiskDecision, Verdict
from tests import builders as b


@pytest.mark.parametrize("name", sorted(b.ALL_BUILDERS))
def test_json_round_trip(name: str) -> None:
    obj = b.ALL_BUILDERS[name]()
    again = type(obj).model_validate_json(obj.model_dump_json())
    assert again == obj


@pytest.mark.parametrize("name", sorted(b.ALL_BUILDERS))
def test_models_are_frozen_and_strict(name: str) -> None:
    obj = b.ALL_BUILDERS[name]()
    field = next(iter(type(obj).model_fields))
    with pytest.raises(ValidationError):
        setattr(obj, field, getattr(obj, field))
    with pytest.raises(ValidationError):
        type(obj).model_validate({**obj.model_dump(), "unexpected": 1})


def test_naive_datetime_rejected() -> None:
    with pytest.raises(ValidationError):
        b.candle(time=datetime(2026, 1, 1))


def test_money_is_decimal_never_float() -> None:
    c = b.candle(close="2005.10")
    assert isinstance(c.close, Decimal)
    assert json.loads(c.model_dump_json())["close"] == "2005.10"


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-1", "0"])
def test_prices_must_be_finite_positive(bad: str) -> None:
    with pytest.raises(ValidationError):
        b.candle(close=bad)


def test_verdict_take_requires_direction() -> None:
    with pytest.raises(ValidationError):
        Verdict(take=True, confidence=50, thesis="x")
    assert Verdict(take=False, confidence=50, thesis="skip").direction is None


@given(st.integers().filter(lambda n: n < 0 or n > 100))
def test_verdict_confidence_bounds(n: int) -> None:
    with pytest.raises(ValidationError):
        Verdict(take=False, confidence=n, thesis="x")


def test_risk_decision_veto_invariants() -> None:
    veto = RiskDecision(action=RiskAction.VETO, size=Decimal(0), ruleset_version="v1")
    assert veto.sl is None
    with pytest.raises(ValidationError):
        RiskDecision(action=RiskAction.VETO, size=Decimal("1"), ruleset_version="v1")
    with pytest.raises(ValidationError):
        RiskDecision(action=RiskAction.APPROVE, size=Decimal(0), ruleset_version="v1")
    with pytest.raises(ValidationError):
        RiskDecision(action=RiskAction.APPROVE, size=Decimal(1), ruleset_version="v1")


def test_order_intent_params_cannot_come_from_text() -> None:
    """Principle 1: price/size/stop are Decimal-only and origin is fixed to the risk engine."""
    intent = b.order_intent()
    assert intent.params_origin == "risk_engine"
    with pytest.raises(ValidationError):
        b.order_intent(params_origin="llm")
    for text in ("buy at market", "about 2000", "1,995"):
        with pytest.raises(ValidationError):
            b.order_intent(sl=text)
    with pytest.raises(ValidationError):
        b.order_intent(qty="0")
    for field in ("qty", "sl", "tp"):
        ann = OrderIntent.model_fields[field].annotation
        assert "str" not in str(ann), f"{field} must not accept free text"


def test_advisory_levels_never_flow_into_intent() -> None:
    assert "advisory_levels" not in OrderIntent.model_fields


def test_dedupe_key_stable() -> None:
    assert b.trigger().dedupe_key() == b.trigger(id=b.uid(99)).dedupe_key()
    assert b.trigger().dedupe_key() != b.trigger(direction=None).dedupe_key()


def test_order_filled_cannot_exceed_qty() -> None:
    with pytest.raises(ValidationError):
        b.order(filled_qty="1")


def test_position_system_tag() -> None:
    assert b.position().system_tagged
    assert not b.position().model_copy(update={"tags": ("manual",)}).system_tagged


def test_snapshot_indicator_lookup() -> None:
    s = b.snapshot()
    assert s.indicator("atr14") == Decimal("5.5")
    assert s.indicator("rsi") is None


def test_candle_default_volume_zero() -> None:
    c = Candle(time=b.T0, open=1, high=2, low=1, close=2)
    assert c.volume == 0
