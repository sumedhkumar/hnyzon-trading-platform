"""Telegram notifier (FR-M12-01, P0): Bot API ``sendMessage`` over HTTPS.

* The bot token is fetched from the key vault per call and never logged, never put in an exception message and never part of
  anything stored: ``httpx`` errors embed the request URL (which contains the token), so they are converted to
  ``NotifierError`` carrying only the exception class name.
* Messages are HTML-escaped and truncated to Telegram's 4096-character limit.
* Approve/reject links become an inline keyboard of URL buttons.
* ``429`` honours ``retry_after``; 5xx and transport errors are retried with backoff; other 4xx are permanent.
"""

from __future__ import annotations

import asyncio
import html
from collections.abc import Awaitable, Callable

import httpx

from app.core.errors import HnyzonError
from app.core.models.ops import Notification
from app.llm.redact import redact

LIMIT = 4096
ICON = {"info": "ℹ️", "warning": "⚠️", "critical": "🚨"}


class NotifierError(HnyzonError):
    code = "notifier_error"


def format_message(n: Notification) -> str:
    text = (
        f"{ICON.get(n.severity, '')} <b>{html.escape(n.title)}</b>\n{html.escape(n.body)}".strip()
    )
    return text[:LIMIT]


class TelegramNotifier:
    name = "telegram"

    def __init__(
        self,
        token: Callable[[], Awaitable[str]],
        chat_id: str,
        *,
        client: httpx.AsyncClient | None = None,
        base_url: str = "https://api.telegram.org",
        timeout: float = 10.0,
        max_attempts: int = 3,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._token, self._chat, self._base = token, chat_id, base_url.rstrip("/")
        self._client = client or httpx.AsyncClient(timeout=timeout)
        self._owns_client = client is None
        self._attempts, self._sleep = max_attempts, sleep

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def send(self, notification: Notification) -> None:
        token = await self._token()
        if not token:
            raise NotifierError(
                "telegram bot token is not configured", missing_input="telegram:token"
            )
        payload: dict[str, object] = {
            "chat_id": self._chat, "text": format_message(notification), "parse_mode": "HTML", "disable_web_page_preview": True,
        }  # fmt: skip
        if notification.actions:
            payload["reply_markup"] = {
                "inline_keyboard": [[{"text": a.label, "url": a.url} for a in notification.actions]]
            }
        url = f"{self._base}/bot{token}/sendMessage"
        last = "unknown error"
        for attempt in range(1, self._attempts + 1):
            try:
                response = await self._client.post(url, json=payload)
            except httpx.HTTPError as exc:  # the message would contain the URL, i.e. the token
                last = f"transport error ({type(exc).__name__})"
                await self._backoff(attempt, None)
                continue
            if response.status_code == 200:
                return
            retry_after = _retry_after(response)
            if response.status_code == 429 or response.status_code >= 500:
                last = f"telegram answered {response.status_code}"
                await self._backoff(attempt, retry_after)
                continue
            raise NotifierError(
                f"telegram rejected the message ({response.status_code}: {_description(response)})"
            )
        raise NotifierError(
            f"telegram did not accept the message after {self._attempts} attempts: {last}"
        )

    async def _backoff(self, attempt: int, retry_after: float | None) -> None:
        if attempt < self._attempts:
            await self._sleep(
                retry_after if retry_after is not None else min(2.0 ** (attempt - 1), 8.0)
            )


def _retry_after(response: httpx.Response) -> float | None:
    try:
        value = response.json().get("parameters", {}).get("retry_after")
    except ValueError:
        return None
    return float(value) if isinstance(value, int | float) else None


def _description(response: httpx.Response) -> str:
    try:
        return redact(str(response.json().get("description", "")))[:200]
    except ValueError:
        return ""
