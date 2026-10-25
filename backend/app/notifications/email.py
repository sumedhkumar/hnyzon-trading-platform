"""E-mail notifier (FR-M12-01, P1): SMTP with STARTTLS, run in a worker thread so the event loop never blocks.

The password comes from the key vault per send. Failures surface as ``NotifierError`` naming only the exception class, never
the server response (which can echo credentials) or the message body.
"""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from collections.abc import Awaitable, Callable
from email.message import EmailMessage

from app.core.models.ops import Notification
from app.notifications.telegram import NotifierError

Transport = Callable[[EmailMessage], None]


def build_message(n: Notification, sender: str, recipient: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"], msg["To"] = sender, recipient
    msg["Subject"] = f"[{n.severity.upper()}] {n.title}"[:200].replace("\n", " ").replace("\r", " ")
    lines = [n.body]
    lines += [f"{a.label}: {a.url}" for a in n.actions]
    msg.set_content("\n\n".join(x for x in lines if x))
    return msg


class EmailNotifier:
    name = "email"

    def __init__(
        self,
        host: str,
        port: int,
        sender: str,
        recipient: str,
        *,
        username: str | None = None,
        password: Callable[[], Awaitable[str | None]] | None = None,
        starttls: bool = True,
        transport: Transport | None = None,
        timeout: float = 15.0,
    ) -> None:
        self._host, self._port, self._sender, self._recipient = host, port, sender, recipient
        self._username, self._password, self._starttls = username, password, starttls
        self._transport, self._timeout = transport, timeout

    async def send(self, notification: Notification) -> None:
        message = build_message(notification, self._sender, self._recipient)
        password = await self._password() if self._password else None
        try:
            if self._transport is not None:
                self._transport(message)
            else:
                await asyncio.to_thread(self._smtp_send, message, password)
        except Exception as exc:
            raise NotifierError(f"e-mail was not sent ({type(exc).__name__})") from None

    def _smtp_send(self, message: EmailMessage, password: str | None) -> None:
        with smtplib.SMTP(self._host, self._port, timeout=self._timeout) as smtp:
            if self._starttls:
                smtp.starttls(context=ssl.create_default_context())
            if self._username and password:
                smtp.login(self._username, password)
            smtp.send_message(message)
