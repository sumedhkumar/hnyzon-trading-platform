"""The user's TradingView Desktop chart as a ``ChartBridge`` (FR-M1-08), through their local MCP bridge (tradingview-bridge).

The bridge reads the chart over TradingView's own debug port; this module only speaks MCP to it. Per capture it points
the chart at the instrument and timeframe, then reads every visible indicator's current value. Everything degrades to
``ChartContext(available=False, note=...)``; chart labels are untrusted and pass the same whitelist as any other bridge.
"""

from __future__ import annotations

import asyncio
import re
import shutil
from pathlib import Path
from typing import Any

from app.core.interfaces import Clock
from app.core.models import ChartContext
from app.data.chart import McpToolClient, NullChartBridge, _indicators
from app.data.mcp_stdio import StdioMcpClient

_TF = {
    "M1": "1",
    "M5": "5",
    "M15": "15",
    "M30": "30",
    "H1": "60",
    "H2": "120",
    "H4": "240",
    "D1": "D",
    "W1": "W",
    "MN1": "M",
}
# typographic minus sign / thin spaces that TradingView puts in its data window
_CLEAN = {0x2212: "-", 0x202F: None, 0x20: None, 0xA0: None}
_NUMBER = re.compile(r"^-?\d[\d,]*(\.\d+)?$")


def tradingview_timeframe(timeframe: str) -> str:
    return _TF.get(timeframe.upper(), timeframe)


def flatten_studies(data: Any) -> dict[str, str]:
    """``{"studies": [{"name": "RSI", "values": {"RSI": "55.2"}}]}`` -> ``{"RSI RSI": "55.2"}`` (numeric values only)."""
    out: dict[str, str] = {}
    studies = data.get("studies") if isinstance(data, dict) else None
    for study in studies or []:
        if not isinstance(study, dict) or not isinstance(study.get("values"), dict):
            continue
        base = str(study.get("name", "")).strip()
        for title, raw in study["values"].items():
            text = str(raw).translate(_CLEAN).strip()
            if _NUMBER.match(text):
                label = base if str(title).strip() in ("", base) else f"{base} {str(title).strip()}"
                out[label[:40]] = text.replace(",", "")
    return out


class TradingViewBridge:
    name = "tradingview"

    def __init__(self, clock: Clock, client: McpToolClient, *, timeout: float = 25.0) -> None:
        self._clock, self._client, self._timeout = clock, client, timeout

    async def capture(self, instrument: str, timeframe: str) -> ChartContext:
        try:
            return await asyncio.wait_for(self._capture(instrument, timeframe), self._timeout)
        except TimeoutError:
            return self._unavailable("timeout")
        except Exception as exc:  # the bridge must never break a decision
            return self._unavailable(type(exc).__name__)

    async def _capture(self, instrument: str, timeframe: str) -> ChartContext:
        notes: list[str] = []
        for tool, args in (
            ("chart_set_symbol", {"symbol": instrument}),
            ("chart_set_timeframe", {"timeframe": tradingview_timeframe(timeframe)}),
        ):
            result = await self._client.call_tool(tool, args)
            if result.is_error:
                notes.append(f"{tool}_failed")
        await asyncio.sleep(1.0)  # let the chart redraw before reading the data window
        studies = await self._client.call_tool("data_get_study_values", {})
        if studies.is_error:
            return self._unavailable("; ".join([*notes, "indicators_failed:tool_error"]))
        values, dropped = _indicators(flatten_studies(studies.data))
        if dropped:
            notes.append(f"indicators_dropped:{dropped}")
        if not values:
            return self._unavailable("; ".join([*notes, "no indicators visible on the chart"]))
        return ChartContext(
            available=True,
            indicator_values=tuple(values),
            generated_at=self._clock.now(),
            note="; ".join(notes) or None,
        )

    def _unavailable(self, reason: str) -> ChartContext:
        return ChartContext(available=False, note=reason[:200], generated_at=self._clock.now())


class SwitchableChartBridge:
    """What the decision pipeline holds: the TradingView bridge can be connected or disconnected at run time."""

    name = "switchable"

    def __init__(self) -> None:
        self._inner: Any = NullChartBridge()
        self._client: StdioMcpClient | None = None
        self.connected_to: str | None = None

    @property
    def connected(self) -> bool:
        return self._client is not None

    @property
    def client(self) -> StdioMcpClient | None:
        """The live MCP client while connected, else None (market-data providers look it up per call)."""
        return self._client

    async def capture(self, instrument: str, timeframe: str) -> ChartContext:
        return await self._inner.capture(instrument, timeframe)  # type: ignore[no-any-return]

    async def connect(self, clock: Clock, client: StdioMcpClient, label: str) -> None:
        await self.disconnect()
        self._client, self._inner, self.connected_to = (
            client,
            TradingViewBridge(clock, client),
            label,
        )

    async def disconnect(self) -> None:
        client, self._client, self._inner, self.connected_to = (
            self._client,
            None,
            NullChartBridge(),
            None,
        )
        if client is not None:
            await client.stop()


def find_bridge_dir(configured: str | None, repo_root: Path) -> Path | None:
    """The folder holding ``src/server.js``: the configured one, else ``tradingview-bridge`` next to the project."""
    for candidate in ([Path(configured)] if configured else []) + [
        repo_root.parent / "tradingview-bridge",
        repo_root / "tradingview-bridge",
    ]:
        if (candidate / "src" / "server.js").is_file():
            return candidate
    return None


def node_command() -> str | None:
    return shutil.which("node")
