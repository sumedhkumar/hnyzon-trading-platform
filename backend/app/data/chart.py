"""Chart context through a pluggable bridge, e.g. a TradingView MCP server (FR-M1-08).

Design rules:
* the core NEVER scrapes TradingView Desktop internals or drives the CDP debug port; a bridge is an
  optional adapter that talks to an MCP server the user runs (TradingView terms: personal use only);
* every failure, timeout or hostile payload degrades to ``ChartContext(available=False, note=..)``;
  nothing here can raise into the decision path;
* chart text (indicator names/labels) is untrusted: names are whitelisted, values must parse as numbers.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from app.core.interfaces import Clock
from app.core.logging import get_logger
from app.core.models import ChartContext, Indicator
from app.data.sanitizer import sanitize_untrusted

log = get_logger(__name__)

MAX_SCREENSHOT_BYTES = 5 * 1024 * 1024
_NAME_OK = re.compile(r"^[A-Za-z0-9_ .()%/+-]{1,40}$")
_ALLOWED_MIME = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


@dataclass(frozen=True)
class McpToolResult:
    is_error: bool = False
    data: Any = None  # structured content (e.g. {"RSI": 55.2})
    image_base64: str | None = None
    mime: str = "image/png"
    text: str | None = None


@runtime_checkable
class McpToolClient(Protocol):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> McpToolResult: ...


@runtime_checkable
class ArtifactStore(Protocol):
    def put(self, content: bytes, extension: str) -> str:
        """Persist bytes and return an opaque reference (never a path from untrusted input)."""
        ...


class LocalFileArtifactStore:
    def __init__(self, directory: Path) -> None:
        self._dir = directory
        directory.mkdir(parents=True, exist_ok=True)

    def put(self, content: bytes, extension: str) -> str:
        name = f"{hashlib.sha256(content).hexdigest()[:32]}.{extension}"
        path = self._dir / name
        if not path.exists():
            path.write_bytes(content)
        return f"file:{name}"


@runtime_checkable
class ChartBridge(Protocol):
    name: str

    async def capture(self, instrument: str, timeframe: str) -> ChartContext: ...


class NullChartBridge:
    name = "null"

    async def capture(self, instrument: str, timeframe: str) -> ChartContext:
        return ChartContext(available=False, note="no chart bridge configured")


def _indicators(data: Any) -> tuple[list[Indicator], int]:
    from decimal import Decimal, InvalidOperation

    out: list[Indicator] = []
    dropped = 0
    if not isinstance(data, dict):
        return out, 1 if data is not None else 0
    for key, value in data.items():
        name = str(key)
        try:
            number = Decimal(str(value))
            checked = sanitize_untrusted(name, source="chart", max_len=40)
            ok = (
                _NAME_OK.fullmatch(name) is not None
                and number.is_finite()
                and not checked.neutralised  # instruction-like text in a label is an attack
            )
        except InvalidOperation:
            ok = False
        if ok:
            out.append(Indicator(name=name, value=number))
        else:
            dropped += 1
    return out, dropped


class McpChartBridge:
    name = "mcp_chart"

    def __init__(
        self,
        clock: Clock,
        client: McpToolClient,
        *,
        store: ArtifactStore | None = None,
        screenshot_tool: str = "chart_screenshot",
        indicators_tool: str = "chart_get_indicators",
        timeout: float = 15.0,
    ) -> None:
        self._clock = clock
        self._client = client
        self._store = store
        self._shot = screenshot_tool
        self._ind = indicators_tool
        self._timeout = timeout

    async def capture(self, instrument: str, timeframe: str) -> ChartContext:
        args = {"symbol": instrument, "timeframe": timeframe}
        try:
            shot, ind = await asyncio.wait_for(
                asyncio.gather(
                    self._client.call_tool(self._shot, args),
                    self._client.call_tool(self._ind, args),
                    return_exceptions=True,
                ),
                timeout=self._timeout,
            )
        except TimeoutError:
            return self._unavailable("timeout")
        except Exception as exc:  # the bridge must never break a decision
            return self._unavailable(type(exc).__name__)

        notes: list[str] = []
        ref = self._screenshot_ref(shot, notes)
        values: list[Indicator] = []
        if isinstance(ind, BaseException):
            notes.append(f"indicators_failed:{type(ind).__name__}")
        elif ind.is_error:
            notes.append("indicators_failed:tool_error")
        else:
            values, dropped = _indicators(ind.data)
            if dropped:
                notes.append(f"indicators_dropped:{dropped}")
        if ref is None and not values:
            return self._unavailable("; ".join(notes) or "empty_result")
        return ChartContext(
            available=True,
            screenshot_ref=ref,
            indicator_values=tuple(values),
            generated_at=self._clock.now(),
            note="; ".join(notes) or None,
        )

    def _screenshot_ref(self, result: object, notes: list[str]) -> str | None:
        if isinstance(result, BaseException):
            notes.append(f"screenshot_failed:{type(result).__name__}")
            return None
        assert isinstance(result, McpToolResult)
        if result.is_error or not result.image_base64:
            notes.append("screenshot_failed:tool_error")
            return None
        ext = _ALLOWED_MIME.get(result.mime)
        if ext is None:
            notes.append("screenshot_rejected:mime")
            return None
        if len(result.image_base64) > MAX_SCREENSHOT_BYTES * 4 // 3 + 8:
            notes.append("screenshot_rejected:too_large")
            return None
        try:
            raw = base64.b64decode(result.image_base64, validate=True)
        except (binascii.Error, ValueError):
            notes.append("screenshot_rejected:bad_base64")
            return None
        if len(raw) > MAX_SCREENSHOT_BYTES:
            notes.append("screenshot_rejected:too_large")
            return None
        if self._store is None:
            notes.append("screenshot_not_stored:no_store")
            return None
        return self._store.put(raw, ext)

    def _unavailable(self, reason: str) -> ChartContext:
        log.warning("chart_bridge_unavailable", bridge=self.name, reason=reason)
        return ChartContext(available=False, note=reason)
