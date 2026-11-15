"""Stop / target prices sent by a TradingView alert are read safely and stay advisory."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.pipeline.risk_inputs import _alert_level


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"stop": "65000.5"}, Decimal("65000.5")),
        ({"sl": 64000}, Decimal("64000")),
        ({"stop_loss": " 1.0821 "}, Decimal("1.0821")),
        ({"stop": "", "sl": "63000"}, Decimal("63000")),  # an empty first key falls through to the next
        ({"stop": "na"}, None),  # TradingView prints "na" for a missing plot
        ({"stop": "NaN"}, None),
        ({"stop": "Infinity"}, None),
        ({"stop": "0"}, None),
        ({"stop": "-5"}, None),
        ({"stop": True}, None),
        ({"stop": None}, None),
        ({}, None),
    ],
)
def test_alert_level_parsing(raw: dict[str, object], expected: Decimal | None) -> None:
    assert _alert_level(raw, "stop", "sl", "stop_loss") == expected


def test_target_keys_are_separate_from_stop_keys() -> None:
    raw = {"stop": "100", "tp": "120"}
    assert _alert_level(raw, "target", "tp", "take_profit") == Decimal("120")
    assert _alert_level(raw, "stop", "sl", "stop_loss") == Decimal("100")
