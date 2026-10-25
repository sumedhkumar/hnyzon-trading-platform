"""Typed domain errors. Fail closed: callers must treat any of these as 'no trade'."""

from __future__ import annotations


class HnyzonError(Exception):
    code = "hnyzon_error"

    def __init__(self, message: str, *, missing_input: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.missing_input = missing_input


class ConfigError(HnyzonError):
    code = "config_error"


class UnknownInstrumentError(HnyzonError):
    code = "unknown_instrument"


class TenantContextError(HnyzonError):
    code = "tenant_context_missing"


class AppendOnlyViolationError(HnyzonError):
    code = "append_only_violation"
