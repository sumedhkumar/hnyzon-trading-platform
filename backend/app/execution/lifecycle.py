"""Order lifecycle (FR-M7-07): created -> sent -> acked -> partial -> filled | rejected | cancelled | unknown.

``unknown`` is a real state, not an error: it means we sent the request and do not know the outcome. It can
only be left by reconciliation (looking the order up by its client id), never by guessing.
"""

from __future__ import annotations

from app.core.enums import OrderState
from app.core.errors import HnyzonError

S = OrderState

TRANSITIONS: dict[OrderState | None, frozenset[OrderState]] = {
    None: frozenset({S.CREATED}),
    S.CREATED: frozenset({S.SENT, S.REJECTED}),
    S.SENT: frozenset({S.ACKED, S.PARTIAL, S.FILLED, S.REJECTED, S.CANCELLED, S.UNKNOWN}),
    S.ACKED: frozenset({S.PARTIAL, S.FILLED, S.CANCELLED, S.REJECTED}),
    S.PARTIAL: frozenset({S.PARTIAL, S.FILLED, S.CANCELLED}),
    S.UNKNOWN: frozenset({S.ACKED, S.PARTIAL, S.FILLED, S.REJECTED, S.CANCELLED}),
    S.FILLED: frozenset(),
    S.REJECTED: frozenset(),
    S.CANCELLED: frozenset(),
}
TERMINAL = frozenset(s for s, nxt in TRANSITIONS.items() if s is not None and not nxt)
OPEN = frozenset({S.SENT, S.ACKED, S.PARTIAL, S.UNKNOWN})  # orders the reconciler must account for


class InvalidOrderTransitionError(HnyzonError):
    code = "invalid_order_transition"


def check_transition(current: OrderState | None, to: OrderState) -> None:
    if to not in TRANSITIONS[current]:
        raise InvalidOrderTransitionError(
            f"order cannot go {current.value if current else 'none'} -> {to.value}",
            missing_input=f"order_transition:{current.value if current else 'none'}->{to.value}",
        )
