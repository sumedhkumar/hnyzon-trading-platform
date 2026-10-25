"""Connecting the user's local TradingView bridge (a Node MCP server) to the decision pipeline.

"Connected" means: Node and the bridge folder exist, the bridge starts, and TradingView Desktop answers over its debug
port. The choice to use it survives restarts as a vault flag, so the app reconnects by itself on the next start.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

from app.core.interfaces import Clock, KeyVault
from app.data.mcp_stdio import McpError, StdioMcpClient
from app.data.tradingview import SwitchableChartBridge, find_bridge_dir, node_command

REPO_ROOT = Path(__file__).resolve().parents[3]
FLAG = "tradingview:enabled"


class TradingViewUnavailable(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


async def connect(
    chart: SwitchableChartBridge, clock: Clock, vault: KeyVault, configured_dir: str | None
) -> dict[str, Any]:
    directory = find_bridge_dir(configured_dir, REPO_ROOT)
    if directory is None:
        raise TradingViewUnavailable(
            "the TradingView bridge folder was not found; set HNYZON_TRADINGVIEW_BRIDGE_DIR to the folder that contains src/server.js"
        )
    node = node_command()
    if node is None:
        raise TradingViewUnavailable(
            "Node.js is not installed (the TradingView bridge needs Node 18+)"
        )
    client = StdioMcpClient([node, "src/server.js"], cwd=directory)
    try:
        health = await client.call_tool("tv_health_check", {})
    except McpError as exc:
        await client.stop()
        raise TradingViewUnavailable(f"the TradingView bridge did not start: {exc}") from None
    data = health.data if isinstance(health.data, dict) else {}
    if health.is_error or not data.get("cdp_connected"):
        await client.stop()
        raise TradingViewUnavailable(
            "TradingView Desktop is not running with its debug port open; start it with scripts/launch_tv_debug.bat in the bridge folder, then try again"
        )
    await chart.connect(clock, client, str(data.get("chart_symbol") or "TradingView"))
    await vault.put_secret(FLAG, "1")
    return {"symbol": data.get("chart_symbol"), "timeframe": data.get("chart_resolution")}


async def disconnect(chart: SwitchableChartBridge, vault: KeyVault) -> None:
    await chart.disconnect()
    with contextlib.suppress(Exception):  # never set: nothing to remove
        await vault.revoke(FLAG)


async def restore(
    chart: SwitchableChartBridge, clock: Clock, vault: KeyVault, configured_dir: str | None
) -> None:
    try:
        await vault.get_secret(FLAG)
    except Exception:
        return
    with contextlib.suppress(
        TradingViewUnavailable
    ):  # TradingView may not be open yet; the setup screen shows that
        await connect(chart, clock, vault, configured_dir)
