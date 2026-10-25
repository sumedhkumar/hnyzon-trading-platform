"""httpx helpers: timeouts everywhere, status -> typed errors, transport injection for tests.

Pattern: reference-repos/Vibe-Trading/agent/backtest/loaders/_http.py (re-implemented).
"""

from __future__ import annotations

from typing import Any

import httpx

from app.data.errors import ProviderHTTPError

DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=5.0)


def make_client(
    *,
    base_url: str = "",
    headers: dict[str, str] | None = None,
    timeout: httpx.Timeout | float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Always pass a transport in tests (httpx.MockTransport); production uses the default."""
    return httpx.AsyncClient(
        base_url=base_url,
        headers={"User-Agent": "hnyzon/0.1", **(headers or {})},
        timeout=DEFAULT_TIMEOUT if timeout is None else timeout,
        transport=transport,
        follow_redirects=False,
    )


def raise_for_status(response: httpx.Response, *, what: str) -> None:
    code = response.status_code
    if code < 400:
        return
    retryable = code == 429 or code >= 500
    raise ProviderHTTPError(f"{what}: HTTP {code}", status=code, retryable=retryable)


async def get_json(
    client: httpx.AsyncClient, url: str, *, params: dict[str, Any] | None = None, what: str
) -> Any:
    response = await client.get(url, params=params)
    raise_for_status(response, what=what)
    try:
        return response.json()
    except ValueError as exc:
        raise ProviderHTTPError(f"{what}: invalid JSON", status=502, retryable=True) from exc
