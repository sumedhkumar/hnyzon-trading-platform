"""Notification fan-out (FR-M12-01/02/09): per-event preferences, throttling, channel isolation, a delivery log.

``NotificationService.emit`` is called from trading paths (pipeline, executor hooks, reconciler, supervisors). It therefore NEVER
raises: a Telegram outage must not stop a risk veto from being recorded. Failures are not silent either - every attempt is stored
in ``notification_log`` (shown in Settings), and an event that no channel could deliver is logged at ERROR.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field

from sqlalchemy import select

from app.core.interfaces import Clock, IdGenerator, Notifier
from app.core.logging import get_logger
from app.core.models.ops import NotificationAction
from app.llm.redact import redact
from app.notifications.approvals import ApprovalService
from app.notifications.events import DEFAULT_ENABLED, EventType, NotificationEvent, render
from app.platform.db.models import NotificationLogRow, NotificationPrefRow
from app.platform.db.session import Database
from app.platform.kv import KeyValueStore

log = get_logger(__name__)
DEFAULT_CHANNELS = ("telegram",)
KNOWN_CHANNELS = ("telegram", "email", "webpush")


@dataclass(frozen=True)
class EventPref:
    enabled: bool
    channels: tuple[str, ...] = DEFAULT_CHANNELS
    mask_amounts: bool = False


@dataclass
class DispatchReport:
    event: EventType
    sent: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    skipped: str | None = None

    @property
    def delivered(self) -> bool:
        return bool(self.sent)


class PrefsStore:
    """Per-tenant, per-event preferences with safe defaults (safety events on, ``new_decision`` off)."""

    def __init__(self, db: Database, clock: Clock, ids: IdGenerator) -> None:
        self._db, self._clock, self._ids = db, clock, ids

    async def get(self, tenant_id: uuid.UUID, event: EventType) -> EventPref:
        async with self._db.session(tenant_id) as s:
            row = (
                await s.execute(
                    select(NotificationPrefRow).where(NotificationPrefRow.event_type == event.value)
                )
            ).scalar_one_or_none()
        if row is None:
            return EventPref(DEFAULT_ENABLED[event])
        return EventPref(row.enabled, tuple(row.channels), row.mask_amounts)

    async def all(self, tenant_id: uuid.UUID) -> dict[str, EventPref]:
        async with self._db.session(tenant_id) as s:
            rows = {
                r.event_type: r for r in (await s.execute(select(NotificationPrefRow))).scalars()
            }
        return {
            e.value: (EventPref(rows[e.value].enabled, tuple(rows[e.value].channels), rows[e.value].mask_amounts) if e.value in rows else EventPref(DEFAULT_ENABLED[e]))
            for e in EventType
        }  # fmt: skip

    async def set(self, tenant_id: uuid.UUID, event: EventType, pref: EventPref) -> None:
        unknown = [c for c in pref.channels if c not in KNOWN_CHANNELS]
        if unknown:
            raise ValueError(f"unknown channel(s) {unknown}; choose from {list(KNOWN_CHANNELS)}")
        async with self._db.session(tenant_id) as s:
            row = (
                await s.execute(
                    select(NotificationPrefRow).where(NotificationPrefRow.event_type == event.value)
                )
            ).scalar_one_or_none()
            if row is None:
                s.add(NotificationPrefRow(id=self._ids.new_id(), tenant_id=tenant_id, event_type=event.value, enabled=pref.enabled, channels=list(pref.channels),
                                          mask_amounts=pref.mask_amounts, updated_at=self._clock.now()))  # fmt: skip
            else:
                row.enabled, row.channels, row.mask_amounts, row.updated_at = (
                    pref.enabled,
                    list(pref.channels),
                    pref.mask_amounts,
                    self._clock.now(),
                )


class NotificationService:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        ids: IdGenerator,
        prefs: PrefsStore,
        channels: Mapping[str, Notifier],
        *,
        kv: KeyValueStore | None = None,
        approvals: ApprovalService | None = None,
        throttle_seconds: float = 60.0,
    ) -> None:
        self._db, self._clock, self._ids = db, clock, ids
        self._prefs, self._channels, self._kv = prefs, dict(channels), kv
        self._approvals, self._throttle = approvals, throttle_seconds

    async def emit(
        self, tenant_id: uuid.UUID, event: NotificationEvent, *, force: bool = False
    ) -> DispatchReport:
        report = DispatchReport(event.type)
        try:
            await self._emit(tenant_id, event, report, force)
        except Exception as exc:  # a notification problem must never break a trading path
            log.error(
                "notification_failed",
                notification_event=event.type.value,
                exc_type=type(exc).__name__,
            )
            report.failed.setdefault("service", type(exc).__name__)
        return report

    async def _emit(
        self, tenant_id: uuid.UUID, event: NotificationEvent, report: DispatchReport, force: bool
    ) -> None:
        pref = await self._prefs.get(tenant_id, event.type)
        if force:  # a test message: every configured channel, whatever the preferences say
            pref = EventPref(True, tuple(self._channels), pref.mask_amounts)
        if not pref.enabled:
            report.skipped = "disabled"
            return
        if event.key and self._kv is not None and not force:
            fresh = await self._kv.set_if_absent(
                f"notify:{tenant_id}:{event.type.value}:{event.key}", "1", ttl=self._throttle
            )
            if not fresh:
                report.skipped = "throttled"
                return
        actions: tuple[NotificationAction, ...] = ()
        if event.approval_for is not None and self._approvals is not None:
            actions = await self._approvals.create_links(tenant_id, event.approval_for)
        message = render(event, mask_amounts=pref.mask_amounts, actions=actions)
        targets = [c for c in pref.channels if c in self._channels]
        if not targets:
            report.skipped = "no configured channel"
            return
        for name in targets:
            try:
                await self._channels[name].send(message)
                report.sent.append(name)
                await self._record(tenant_id, event, name, "ok", None)
            except Exception as exc:
                detail = f"{type(exc).__name__}: {getattr(exc, 'message', '')}"[:300]
                report.failed[name] = detail
                await self._record(tenant_id, event, name, "failed", detail)
        if not report.sent:
            log.error(
                "notification_undelivered", notification_event=event.type.value, channels=targets
            )

    async def _record(
        self,
        tenant_id: uuid.UUID,
        event: NotificationEvent,
        channel: str,
        status: str,
        error: str | None,
    ) -> None:
        async with self._db.session(tenant_id) as s:
            s.add(NotificationLogRow(id=self._ids.new_id(), tenant_id=tenant_id, event_type=event.type.value, channel=channel, status=status, error=error, title=redact(event.title)[:120], created_at=self._clock.now()))  # fmt: skip

    async def recent(self, tenant_id: uuid.UUID, limit: int = 50) -> list[NotificationLogRow]:
        async with self._db.session(tenant_id) as s:
            return list(
                (
                    await s.execute(
                        select(NotificationLogRow)
                        .order_by(NotificationLogRow.created_at.desc())
                        .limit(limit)
                    )
                ).scalars()
            )
