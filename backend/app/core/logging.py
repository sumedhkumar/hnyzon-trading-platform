"""Structured JSON logging with correlation ids and secret redaction (FR-M12-04, NFR Security).

Principle: secrets/account numbers must never reach logs or prompts. Redaction is key-based
(``api_key``, ``token``...), value-based (bearer tokens, ``sk-`` keys, JWTs, long digit runs) and
applies recursively to nested structures.
"""

from __future__ import annotations

import contextvars
import logging
import re
import sys
import uuid
from collections.abc import Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from typing import Any, TextIO

import structlog

REDACTED = "***REDACTED***"

correlation_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "correlation_id", default=None
)

_SENSITIVE_KEY = re.compile(
    r"(api[_-]?key|secret|token|passw(or)?d|authorization|private[_-]?key|key[_-]?ref|"
    r"credential|account[_-]?(no|num|number|id)|cookie|signature|hmac)",
    re.IGNORECASE,
)
_VALUE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer " + REDACTED),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), REDACTED),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"), REDACTED),
    (re.compile(r"(?i)\b(api[_-]?key|secret|token|password)=([^\s&]+)"), r"\1=" + REDACTED),
)
# 9+ digit runs look like account numbers; keep last 4. Lookarounds skip UUID segments.
_DIGITS = re.compile(r"(?<![\w-])(\d{5,})(\d{4})(?![\w-])")


def redact_string(value: str) -> str:
    for pattern, repl in _VALUE_PATTERNS:
        value = pattern.sub(repl, value)
    return _DIGITS.sub(lambda m: "*" * len(m.group(1)) + m.group(2), value)


def redact(value: Any, *, _key: str | None = None) -> Any:
    if _key is not None and _SENSITIVE_KEY.search(_key):
        return REDACTED
    if isinstance(value, str):
        return redact_string(value)
    if isinstance(value, Mapping):
        return {k: redact(v, _key=str(k)) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [redact(v) for v in value]
    return value


def redaction_processor(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    return {k: redact(v, _key=k) if k != "event" else redact(v) for k, v in event_dict.items()}


def correlation_processor(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    cid = correlation_id_var.get()
    if cid and "correlation_id" not in event_dict:
        event_dict["correlation_id"] = cid
    return event_dict


def new_correlation_id() -> str:
    return uuid.uuid4().hex


@contextmanager
def correlation(cid: str | None = None) -> Iterator[str]:
    """Bind a correlation id for the duration of a trigger/request (propagates via contextvars)."""
    value = cid or new_correlation_id()
    token = correlation_id_var.set(value)
    try:
        yield value
    finally:
        correlation_id_var.reset(token)


def configure_logging(level: str = "INFO", stream: TextIO | None = None) -> None:
    out = stream or sys.stdout
    logging.basicConfig(level=level, stream=out, format="%(message)s", force=True)
    structlog.configure(
        processors=[
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            correlation_processor,
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            redaction_processor,  # last before rendering: nothing sensitive can be added after
            structlog.processors.JSONRenderer(default=str),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelName(level)),
        logger_factory=structlog.PrintLoggerFactory(file=out),
        cache_logger_on_first_use=False,
    )


def get_logger(name: str | None = None) -> structlog.typing.FilteringBoundLogger:
    return structlog.get_logger(name)  # type: ignore[no-any-return]
