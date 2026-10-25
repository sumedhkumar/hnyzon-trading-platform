"""Data-layer errors. Callers treat every one of these as 'input unavailable' (fail closed)."""

from __future__ import annotations

from app.core.errors import HnyzonError


class DataError(HnyzonError):
    code = "data_error"


class ProviderUnavailableError(DataError):
    """The provider failed and no usable (even stale) cached value exists."""

    code = "provider_unavailable"


class CircuitOpenError(ProviderUnavailableError):
    code = "circuit_open"


class ProviderHTTPError(DataError):
    code = "provider_http_error"

    def __init__(self, message: str, *, status: int, retryable: bool) -> None:
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class LookAheadError(DataError):
    """A provider returned data newer than ``as_of`` (backtest integrity violation, FR-M9-03)."""

    code = "look_ahead_violation"


class ProviderConfigError(DataError):
    code = "provider_config_error"
