"""The TradingView bridge: study-value parsing, the chart adapter, the stdio MCP client and the connect flow."""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from app.core.clock import FakeClock
from app.data.chart import McpToolResult
from app.data.mcp_stdio import McpError, StdioMcpClient
from app.data.tradingview import (
    SwitchableChartBridge,
    TradingViewBridge,
    find_bridge_dir,
    flatten_studies,
    tradingview_timeframe,
)
from app.platform import tradingview_setup
from app.platform.vault_local import LocalEncryptedVault, generate_key

SERVER = textwrap.dedent(
    """
    import json, sys
    for line in sys.stdin:
        m = json.loads(line)
        if "id" not in m:
            continue
        method, args = m["method"], m.get("params", {})
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "fake"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "tv_health_check"}, {"name": "data_get_study_values"}]}
        elif args.get("name") == "tv_health_check":
            result = {"content": [{"type": "text", "text": json.dumps({"success": True, "cdp_connected": True, "chart_symbol": "OANDA:EURUSD", "chart_resolution": "15"})}]}
        elif args.get("name") == "data_get_study_values":
            study = {"name": "RSI", "values": {"RSI": "55.2", "MA": "1,234.5", "Label": "n/a"}}
            result = {"content": [{"type": "text", "text": json.dumps({"studies": [study]})}]}
        elif args.get("name") == "boom":
            result = {"isError": True, "content": [{"type": "text", "text": "not json"}]}
        else:
            result = {"content": [{"type": "text", "text": "{}"}]}
        print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": result}), flush=True)
    """
)


@pytest.fixture
def server(tmp_path: Path) -> Path:
    (tmp_path / "server.py").write_text(SERVER)
    return tmp_path


def client(server: Path) -> StdioMcpClient:
    return StdioMcpClient([sys.executable, "server.py"], cwd=server, timeout=10)


def test_study_values_are_flattened_to_clean_numbers() -> None:
    data = {
        "studies": [
            {
                "name": "RSI",
                "values": {"RSI": "55.2", "MA": "1,234.5", "Label": "n/a", "Neg": "−3.5"},
            },
            "junk",
            {"name": "x", "values": 3},
        ]
    }
    assert flatten_studies(data) == {"RSI": "55.2", "RSI MA": "1234.5", "RSI Neg": "-3.5"}
    assert flatten_studies(None) == {} and flatten_studies({"studies": None}) == {}


def test_timeframes_follow_tradingview_notation() -> None:
    assert [tradingview_timeframe(t) for t in ("M15", "H1", "h4", "D1", "X9")] == [
        "15",
        "60",
        "240",
        "D",
        "X9",
    ]


async def test_the_stdio_client_calls_tools_and_parses_results(server: Path) -> None:
    c = client(server)
    try:
        assert await c.list_tools() == ["tv_health_check", "data_get_study_values"]
        health = await c.call_tool("tv_health_check", {})
        assert health.data["cdp_connected"] is True and not health.is_error
        bad = await c.call_tool("boom", {})
        assert bad.is_error and bad.data is None and bad.text == "not json"
        assert c.running
    finally:
        await c.stop()
    assert not c.running


async def test_a_missing_server_command_is_an_mcp_error(tmp_path: Path) -> None:
    with pytest.raises(McpError):
        await StdioMcpClient(["definitely-not-a-real-program"], cwd=tmp_path).start()


async def test_the_chart_bridge_reads_indicators_from_the_chart(
    server: Path, clock: FakeClock
) -> None:
    c = client(server)
    try:
        ctx = await TradingViewBridge(clock, c).capture("EURUSD", "M15")
    finally:
        await c.stop()
    assert ctx.available and {i.name: str(i.value) for i in ctx.indicator_values} == {
        "RSI": "55.2",
        "RSI MA": "1234.5",
    }


class _Fake:
    def __init__(self, **results: McpToolResult) -> None:
        self.results, self.calls = results, []  # type: ignore[var-annotated]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> McpToolResult:
        self.calls.append((name, arguments))
        if isinstance(self.results.get(name), Exception):
            raise self.results[name]  # type: ignore[misc]
        return self.results.get(name, McpToolResult(data={}))


async def test_the_chart_bridge_degrades_instead_of_raising(clock: FakeClock) -> None:
    failing = _Fake(
        data_get_study_values=McpToolResult(is_error=True),
        chart_set_symbol=McpToolResult(is_error=True),
    )
    ctx = await TradingViewBridge(clock, failing).capture("EURUSD", "H1")  # type: ignore[arg-type]
    assert (
        not ctx.available
        and "indicators_failed" in (ctx.note or "")
        and "chart_set_symbol_failed" in (ctx.note or "")
    )
    empty = await TradingViewBridge(clock, _Fake()).capture("EURUSD", "H1")  # type: ignore[arg-type]
    assert not empty.available and "no indicators" in (empty.note or "")
    broken = _Fake(chart_set_symbol=RuntimeError("x"))
    assert (await TradingViewBridge(clock, broken).capture("EURUSD", "H1")).note == "RuntimeError"  # type: ignore[arg-type]


async def test_the_switchable_bridge_is_unavailable_until_connected(
    server: Path, clock: FakeClock
) -> None:
    chart = SwitchableChartBridge()
    assert not chart.connected and not (await chart.capture("EURUSD", "M15")).available
    await chart.connect(clock, client(server), "OANDA:EURUSD")
    assert chart.connected and chart.connected_to == "OANDA:EURUSD"
    assert (await chart.capture("EURUSD", "M15")).available
    await chart.disconnect()
    assert not chart.connected and not (await chart.capture("EURUSD", "M15")).available


def test_the_bridge_folder_is_found_next_to_the_project(tmp_path: Path) -> None:
    (tmp_path / "tradingview-bridge" / "src").mkdir(parents=True)
    (tmp_path / "tradingview-bridge" / "src" / "server.js").write_text("")
    project = tmp_path / "hnyzon"
    project.mkdir()
    assert find_bridge_dir(None, project) == tmp_path / "tradingview-bridge"
    assert find_bridge_dir(str(tmp_path / "nope"), project) == tmp_path / "tradingview-bridge"
    assert find_bridge_dir(None, tmp_path / "elsewhere" / "x") is None


async def test_connect_reports_why_it_cannot_and_remembers_success(
    server: Path, clock: FakeClock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vault = LocalEncryptedVault(tmp_path / "v.json", SecretStr(generate_key()))
    chart = SwitchableChartBridge()
    monkeypatch.setattr(tradingview_setup, "REPO_ROOT", tmp_path / "nowhere" / "x")
    with pytest.raises(tradingview_setup.TradingViewUnavailable, match="folder"):
        await tradingview_setup.connect(chart, clock, vault, str(tmp_path / "missing"))
    bridge = tmp_path / "bridge"
    (bridge / "src").mkdir(parents=True)
    (bridge / "src" / "server.js").write_text("")
    monkeypatch.setattr(tradingview_setup, "node_command", lambda: None)
    with pytest.raises(tradingview_setup.TradingViewUnavailable, match="Node"):
        await tradingview_setup.connect(chart, clock, vault, str(bridge))
    (bridge / "src" / "server.js").write_text("")
    monkeypatch.setattr(tradingview_setup, "node_command", lambda: sys.executable)
    monkeypatch.setattr(
        "app.platform.tradingview_setup.StdioMcpClient", lambda cmd, cwd: client(server)
    )
    info = await tradingview_setup.connect(chart, clock, vault, str(bridge))
    assert info == {"symbol": "OANDA:EURUSD", "timeframe": "15"} and chart.connected
    await tradingview_setup.disconnect(chart, vault)
    assert not chart.connected
    await tradingview_setup.restore(
        chart, clock, vault, str(bridge)
    )  # flag was removed: stays disconnected
    assert not chart.connected
    await tradingview_setup.connect(chart, clock, vault, str(bridge))
    await chart.disconnect()
    await tradingview_setup.restore(
        chart, clock, vault, str(bridge)
    )  # flag set: reconnects by itself
    assert chart.connected
    await chart.disconnect()
