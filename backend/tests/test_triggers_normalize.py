"""FR-M2-01/03: TradingView, generic JSON, MQL5, manual and scheduled inputs -> NormalizedSignal."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from app.core.enums import Side, TriggerSource
from app.core.instruments import InstrumentMaster
from app.triggers.normalize import (
    MAX_RAW_BYTES,
    TriggerRejectedError,
    bounded_raw,
    dedupe_key,
    floor_to_timeframe,
    normalize_manual,
    normalize_scheduled,
    normalize_webhook,
    parse_direction,
    parse_time,
    parse_timeframe,
    scrub,
)

M = InstrumentMaster.from_yaml()
NOW = datetime(2026, 1, 5, 9, 7, 30, tzinfo=UTC)


def body(**kw: object) -> bytes:
    base = {"strategy": "gold-sweep", "ticker": "OANDA:XAUUSD", "interval": "15",
            "action": "buy", "time": "2026-01-05T09:00:00Z"}  # fmt: skip
    return json.dumps({**base, **kw}).encode()


def test_tradingview_alert_template() -> None:
    """The documented TradingView message, after TradingView substitutes its {{placeholders}}."""
    sig = normalize_webhook(body(token="s3cret"), M, NOW)
    assert (sig.strategy_ref, sig.instrument, sig.timeframe) == ("gold-sweep", "XAUUSD", "M15")
    assert sig.direction is Side.BUY and sig.source is TriggerSource.WEBHOOK
    assert sig.bar_time == datetime(2026, 1, 5, 9, 0, tzinfo=UTC) and sig.bar_time_derived is False
    assert "token" not in sig.raw and sig.raw["ticker"] == "OANDA:XAUUSD"  # secret scrubbed


def test_generic_and_mql5_payload() -> None:
    mql5 = json.dumps({"strategy": "ea-1", "instrument": "XAUUSDm", "timeframe": "M15",
                       "direction": "sell", "bar_time": 1767603600}).encode()  # fmt: skip
    sig = normalize_webhook(mql5, M, NOW)
    assert (sig.instrument, sig.direction, sig.bar_time) == (
        "XAUUSD", Side.SELL, datetime.fromtimestamp(1767603600, UTC)
    )  # fmt: skip
    ms = normalize_webhook(body(time=1767603600000), M, NOW)  # epoch milliseconds accepted
    assert ms.bar_time == datetime.fromtimestamp(1767603600, UTC)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("1", "M1"), ("5", "M5"), ("15", "M15"), ("60", "H1"), ("240", "H4"), ("D", "D1"),
     ("1D", "D1"), ("W", "W1"), ("m15", "M15"), ("H1", "H1"), (60, "H1")],
)  # fmt: skip
def test_timeframe_mapping(raw: object, expected: str) -> None:
    assert parse_timeframe(raw) == expected


@pytest.mark.parametrize("raw", ["7", "banana", "", "M7"])
def test_unknown_timeframe_rejected(raw: str) -> None:
    with pytest.raises(TriggerRejectedError) as e:
        parse_timeframe(raw)
    assert e.value.reason == "unknown_timeframe" and e.value.status == 422


@pytest.mark.parametrize(
    ("raw", "side"),
    [("buy", Side.BUY), ("LONG", Side.BUY), ("enter long", Side.BUY), ("sell", Side.SELL),
     ("Short", Side.SELL), ("entry-short", Side.SELL), (None, None), ("", None)],
)  # fmt: skip
def test_direction_mapping(raw: object, side: Side | None) -> None:
    assert parse_direction(raw) is side


def test_exit_actions_are_acknowledged_not_rejected() -> None:
    sig = normalize_webhook(body(action="close"), M, NOW)
    assert sig.ignored == "unsupported_action:close" and sig.direction is None
    assert (
        normalize_webhook(body(action="Exit Long"), M, NOW).ignored
        == "unsupported_action:exit_long"
    )
    with pytest.raises(TriggerRejectedError) as e:
        normalize_webhook(body(action="yolo"), M, NOW)
    assert e.value.reason == "bad_direction"


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ({"ticker": "XAUUSD", "interval": "15"}, "missing_field:strategy"),
        ({"strategy": "s", "interval": "15"}, "missing_field:instrument"),
        ({"strategy": "s", "ticker": "XAUUSD"}, "missing_field:timeframe"),
        ({"strategy": "s", "ticker": "DOGEUSD", "interval": "15"}, "unknown_instrument"),
        (
            {"strategy": "s", "ticker": "XAUUSD", "interval": "15", "time": "tomorrow-ish"},
            "bad_time",
        ),
        (
            {"strategy": "s", "ticker": "XAUUSD", "interval": "15", "time": "2099-01-01T00:00:00Z"},
            "bad_time",
        ),
    ],
)
def test_rejections_name_the_problem(payload: dict[str, object], reason: str) -> None:
    with pytest.raises(TriggerRejectedError) as e:
        normalize_webhook(json.dumps(payload).encode(), M, NOW)
    assert e.value.reason == reason


@pytest.mark.parametrize("bad", [b"", b"not json", b"[1,2,3]", b'"str"', b"\xff\xfe"])
def test_invalid_json_bodies(bad: bytes) -> None:
    with pytest.raises(TriggerRejectedError) as e:
        normalize_webhook(bad, M, NOW)
    assert e.value.reason == "invalid_json"


def test_missing_bar_time_is_derived_from_receipt_time() -> None:
    payload = json.loads(body())
    del payload["time"]
    sig = normalize_webhook(json.dumps(payload).encode(), M, NOW)
    assert sig.bar_time == datetime(2026, 1, 5, 9, 0, tzinfo=UTC) and sig.bar_time_derived is True


def test_bar_time_is_floored_to_the_timeframe_so_polls_dedupe() -> None:
    a = normalize_webhook(body(time="2026-01-05T09:00:00Z"), M, NOW)
    b = normalize_webhook(body(time="2026-01-05T09:04:59Z"), M, NOW)
    assert a.bar_time == b.bar_time and dedupe_key("s1", a) == dedupe_key("s1", b)
    c = normalize_webhook(body(action="sell"), M, NOW)
    assert dedupe_key("s1", c) != dedupe_key("s1", a)  # direction is part of the key
    assert dedupe_key("s2", a) != dedupe_key("s1", a)  # so is the strategy
    assert dedupe_key("s1", a) == "s1|XAUUSD|buy|2026-01-05T09:00:00+00:00"


def test_manual_trigger_uses_the_exact_second() -> None:
    sig = normalize_manual(
        {"strategy": "s", "instrument": "gold", "timeframe": "M15", "direction": "buy"}, M, NOW
    )
    assert sig.source is TriggerSource.MANUAL and sig.bar_time == NOW.replace(microsecond=0)
    later = normalize_manual({"strategy": "s", "instrument": "gold", "timeframe": "M15", "direction": "buy"},
                             M, NOW + timedelta(seconds=1))  # fmt: skip
    assert dedupe_key("s", later) != dedupe_key("s", sig)


def test_scheduled_events_dedupe_on_the_scheduled_bar() -> None:
    fire = datetime(2026, 1, 5, 7, 0, 3, tzinfo=UTC)
    a = normalize_scheduled("s", "XAUUSD", "H1", fire, M)
    b = normalize_scheduled("s", "XAUUSD", "H1", fire + timedelta(seconds=40), M)  # a re-run
    assert a.source is TriggerSource.CRON and a.bar_time == datetime(2026, 1, 5, 7, 0, tzinfo=UTC)
    assert dedupe_key("s", a) == dedupe_key("s", b)
    rule = normalize_scheduled("s", "BTCUSDT.P", "M5", fire, M, source=TriggerSource.RULE, direction=Side.BUY,
                               raw={"origin": "chart_poll", "api_key": "leak"})  # fmt: skip
    assert rule.instrument == "BTCUSDT" and rule.raw == {"origin": "chart_poll"}
    with pytest.raises(TriggerRejectedError):
        normalize_scheduled("s", "NOPE", "H1", fire, M)


def test_scrub_removes_secrets_recursively_and_raw_is_bounded() -> None:
    dirty = {"a": 1, "Token": "x", "nested": {"passphrase": "y", "ok": [{"api_key": "z", "v": 2}]}}
    assert scrub(dirty) == {"a": 1, "nested": {"ok": [{"v": 2}]}}
    huge = {"strategy": "s", "blob": "x" * (MAX_RAW_BYTES + 10)}
    out = bounded_raw(huge)
    assert out["_raw_truncated"] is True and out["keys"] == ["blob", "strategy"]


def test_time_helpers() -> None:
    assert parse_time("2026-01-05T09:00:00") == datetime(
        2026, 1, 5, 9, 0, tzinfo=UTC
    )  # naive = UTC
    assert parse_time("2026-01-05T14:30:00+05:30") == datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
    assert parse_time("1767603600") == datetime.fromtimestamp(1767603600, UTC)
    assert floor_to_timeframe(datetime(2026, 1, 5, 9, 59, 59, tzinfo=UTC), "H1") == datetime(
        2026, 1, 5, 9, 0, tzinfo=UTC
    )
