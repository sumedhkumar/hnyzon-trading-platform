"""Broker errors with human-readable messages (FR-M7-11) and an explicit 'outcome unknown' class.

The critical distinction for safety:
* ``BrokerRejected``    - the venue DEFINITELY refused: nothing was created, retrying the same intent is safe.
* ``BrokerUnavailable`` - the request DEFINITELY never reached the venue (e.g. connection refused before send).
* ``UnknownOutcome``    - the request may or may not have been executed (timeout, dropped connection after send).
                          NEVER retry blindly: reconcile by client order id first (FR-M7-04).
"""

from __future__ import annotations

from app.core.errors import HnyzonError


class BrokerError(HnyzonError):
    code = "broker_error"

    def human(self) -> str:
        return self.message


class BrokerRejected(BrokerError):
    code = "broker_rejected"

    def __init__(self, reason: str, message: str | None = None) -> None:
        super().__init__(
            message or HUMAN.get(reason, f"The broker refused the order ({reason})."),
            missing_input=reason,
        )
        self.reason = reason

    def human(self) -> str:
        return self.message


class BrokerUnavailable(BrokerError):
    code = "broker_unavailable"


class UnknownOutcome(BrokerError):
    code = "unknown_outcome"


class BrokerAuthError(BrokerError):
    code = "broker_auth_error"


class BrokerRateLimited(BrokerError):
    code = "broker_rate_limited"

    def __init__(self, message: str, retry_after: float = 1.0) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class EnvironmentMismatchError(BrokerError):
    code = "environment_mismatch"


HUMAN: dict[str, str] = {
    "insufficient_margin": "Not enough free margin for this order size.",
    "invalid_quantity": "The quantity is not allowed for this instrument (lot step / minimum / maximum).",
    "environment_mismatch": "The order's environment (paper/demo/live) does not match this broker account.",
    "market_closed": "The market is closed for this instrument.",
    "invalid_stops": "The stop-loss or take-profit is on the wrong side of the price or too close to it.",
    "price_moved": "The price moved too far from the signal price.",
    "duplicate": "The venue already has an order with this id.",
    "unknown_position": "The position does not exist (already closed?).",
    "unknown_order": "The order does not exist.",
    "already_filled": "The order is already completely filled.",
    "unsupported": "The venue does not support this operation.",
    "trading_disabled": "Trading is disabled for this symbol or account.",
}


def human_message(exc: BaseException) -> str:
    """Safe, user-facing explanation (never includes credentials or raw venue payloads)."""
    if isinstance(exc, BrokerError):
        return exc.human()
    return "An unexpected broker problem occurred."
