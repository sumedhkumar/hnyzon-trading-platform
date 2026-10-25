"""FR-M12-04: JSON logs, correlation ids, and proof that secrets never reach the log stream."""

from __future__ import annotations

import io
import json

import pytest

from app.core.logging import (
    REDACTED,
    configure_logging,
    correlation,
    correlation_id_var,
    get_logger,
    redact,
    redact_string,
)


def _lines(buf: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(x) for x in buf.getvalue().splitlines() if x.strip()]


@pytest.mark.parametrize(
    "key",
    ["api_key", "API-KEY", "secret", "access_token", "password", "Authorization",
     "private_key", "key_ref", "account_number", "account_id", "cookie", "hmac_signature"],
)  # fmt: skip
def test_sensitive_keys_are_redacted(key: str) -> None:
    assert redact({key: "hunter2"}) == {key: REDACTED}


def test_nested_structures_redacted() -> None:
    out = redact({"a": [{"broker": {"api_secret": "x", "venue": "mt5"}}], "ok": 1})
    assert out == {"a": [{"broker": {"api_secret": REDACTED, "venue": "mt5"}}], "ok": 1}


@pytest.mark.parametrize(
    ("raw", "must_not_contain"),
    [
        ("Authorization: Bearer abcdefghijklmnop1234", "abcdefghijklmnop1234"),
        # secret-scan: allow-next
        ("key sk-ant-abcdefghijklmnopqrstu used", "abcdefghijklmnopqrstu"),
        # secret-scan: allow-next
        ("jwt eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.sgnaturepart", "eyJhbGciOiJIUzI1NiJ9"),
        ("url?api_key=SUPERSECRET&x=1", "SUPERSECRET"),
        ("acct 123456789012 failed", "123456789012"),
    ],
)
def test_secret_values_in_strings_are_redacted(raw: str, must_not_contain: str) -> None:
    assert must_not_contain not in redact_string(raw)


def test_account_number_keeps_last_four_only() -> None:
    assert redact_string("acct 123456789012") == "acct ********9012"


def test_uuids_and_short_numbers_are_not_mangled() -> None:
    text = "id 00000000-0000-0000-0000-000000002329 price 2005.10 qty 12345678"
    assert redact_string(text) == text


def test_end_to_end_json_log_redacts_and_correlates() -> None:
    buf = io.StringIO()
    configure_logging("INFO", stream=buf)
    log = get_logger("t")
    with correlation("abc123") as cid:
        assert correlation_id_var.get() == cid == "abc123"
        # secret-scan: allow-next
        log.info("order_sent", api_key="sk-live-SECRETSECRETSECRET1", venue="bybit",
                 detail={"password": "pw", "note": "Bearer zzzzzzzzzzzzzzzz"})  # fmt: skip
    log.info("after")
    raw = buf.getvalue()
    for leaked in ("SECRETSECRET", "zzzzzzzz", '"pw"'):
        assert leaked not in raw
    first, second = _lines(buf)
    assert first["correlation_id"] == "abc123" and first["api_key"] == REDACTED
    assert first["event"] == "order_sent" and first["venue"] == "bybit"
    assert "correlation_id" not in second  # context reset after the block
    assert first["level"] == "info" and "timestamp" in first


def test_correlation_generates_id_and_nests() -> None:
    with correlation() as outer:
        assert len(outer) == 32
        with correlation("inner") as inner:
            assert correlation_id_var.get() == inner
        assert correlation_id_var.get() == outer


def test_log_level_filters() -> None:
    buf = io.StringIO()
    configure_logging("WARNING", stream=buf)
    get_logger("t").info("hidden")
    get_logger("t").warning("shown")
    assert [x["event"] for x in _lines(buf)] == ["shown"]
