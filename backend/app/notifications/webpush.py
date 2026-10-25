"""Web-push notifier scaffold (FR-M12-01 P1, FR-M10-09 P2): PWA subscriptions and VAPID delivery.

Delivery needs the optional ``pywebpush`` package and a VAPID key pair; neither is a hard dependency. Without them ``send`` raises
``NotifierError("web push is not configured")`` so the notification service records a clear failure instead of silently dropping
the message. Subscriptions (endpoint + the browser's public keys) are stored per tenant by the API; nothing here is live-verified.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from app.core.models.ops import Notification
from app.notifications.telegram import NotifierError


@dataclass(frozen=True)
class PushSubscription:
    endpoint: str
    p256dh: str
    auth: str

    def as_info(self) -> dict[str, object]:
        return {"endpoint": self.endpoint, "keys": {"p256dh": self.p256dh, "auth": self.auth}}


Sender = Callable[[dict[str, object], str], None]  # (subscription_info, json payload) -> None


def _default_sender(vapid_private_key: str, subject: str) -> Sender | None:
    try:
        from pywebpush import webpush  # type: ignore[import-not-found,unused-ignore]
    except ImportError:
        return None

    def send(info: dict[str, object], payload: str) -> None:
        webpush(
            subscription_info=info,
            data=payload,
            vapid_private_key=vapid_private_key,
            vapid_claims={"sub": subject},
        )

    return send


class WebPushNotifier:
    name = "webpush"

    def __init__(
        self,
        subscriptions: Callable[[], Awaitable[list[PushSubscription]]],
        *,
        vapid_private_key: str | None = None,
        subject: str = "mailto:admin@localhost",
        sender: Sender | None = None,
    ) -> None:
        self._subscriptions = subscriptions
        self._sender = sender or (
            _default_sender(vapid_private_key, subject) if vapid_private_key else None
        )

    @property
    def configured(self) -> bool:
        return self._sender is not None

    async def send(self, notification: Notification) -> None:
        if self._sender is None:
            raise NotifierError(
                "web push is not configured (install pywebpush and set a VAPID key)"
            )
        payload = json.dumps(
            {"title": notification.title, "body": notification.body, "event": notification.event_type, "actions": [{"label": a.label, "url": a.url} for a in notification.actions]}
        )  # fmt: skip
        failures = 0
        subs = await self._subscriptions()
        for sub in subs:
            try:
                await asyncio.to_thread(self._sender, sub.as_info(), payload)
            except Exception:
                failures += 1
        if subs and failures == len(subs):
            raise NotifierError("web push failed for every subscription")
