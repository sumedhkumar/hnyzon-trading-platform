"""What the platform tells people about (FR-M12-02), and how each message is rendered safely (FR-M12-09).

An event carries free-text lines, money amounts as numbers (so they can be masked) and an optional request for approve/reject
links. ``render`` is the single place where an event becomes text: every line goes through the secret scrubber and amounts are
replaced by bullets when the recipient asked for masking. Nothing else builds notification text.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

from app.core.models.ops import Notification, NotificationAction
from app.llm.redact import redact

MASK = "••••"
MAX_TITLE = 120
MAX_BODY = 3500


class EventType(StrEnum):
    NEW_DECISION = "new_decision"
    APPROVAL_NEEDED = "approval_needed"
    ORDER_RESULT = "order_result"
    RISK_VETO = "risk_veto"
    DAILY_LOSS = "daily_loss_threshold"
    KILL_SWITCH = "kill_switch"
    BROKER_DISCONNECT = "broker_disconnect"
    RECONCILIATION_MISMATCH = "reconciliation_mismatch"
    WEEKLY_REPORT = "weekly_report"
    JOB_FAILED = "job_failed"
    SERVICE_STATE = "service_state"
    SESSION_BRIEF = "session_brief"


SEVERITY: dict[EventType, str] = {
    EventType.NEW_DECISION: "info",
    EventType.APPROVAL_NEEDED: "warning",
    EventType.ORDER_RESULT: "info",
    EventType.RISK_VETO: "info",
    EventType.DAILY_LOSS: "critical",
    EventType.KILL_SWITCH: "critical",
    EventType.BROKER_DISCONNECT: "critical",
    EventType.RECONCILIATION_MISMATCH: "critical",
    EventType.WEEKLY_REPORT: "info",
    EventType.JOB_FAILED: "warning",
    EventType.SERVICE_STATE: "warning",
    EventType.SESSION_BRIEF: "info",
}
# Safety and money events are on by default; chatty ones are opt-in.
DEFAULT_ENABLED: dict[EventType, bool] = {t: t is not EventType.NEW_DECISION for t in EventType}


@dataclass(frozen=True)
class NotificationEvent:
    type: EventType
    title: str
    lines: tuple[str, ...] = ()
    amounts: tuple[tuple[str, Decimal], ...] = ()
    key: str | None = None  # events with the same key inside the throttle window are sent once
    approval_for: uuid.UUID | None = (
        None  # decision awaiting a human: the service attaches signed approve/reject links
    )
    extra: dict[str, str] = field(default_factory=dict)

    @property
    def severity(self) -> str:
        return SEVERITY[self.type]


def _amount(label: str, value: Decimal, *, masked: bool) -> str:
    return f"{label}: {MASK}" if masked else f"{label}: {value:,.2f}"


def render(
    event: NotificationEvent,
    *,
    mask_amounts: bool = False,
    actions: tuple[NotificationAction, ...] = (),
) -> Notification:
    """Event -> the text that leaves the system. Free text is scrubbed; amounts may be masked; length is bounded."""
    title = redact(event.title).strip()[:MAX_TITLE] or event.type.value
    body_lines = [redact(line).strip() for line in event.lines if line.strip()]
    body_lines += [_amount(label, value, masked=mask_amounts) for label, value in event.amounts]
    body = "\n".join(body_lines)[:MAX_BODY]
    return Notification(
        event_type=event.type.value, title=title, body=body, severity=event.severity,
        actions=actions,
    )  # fmt: skip
