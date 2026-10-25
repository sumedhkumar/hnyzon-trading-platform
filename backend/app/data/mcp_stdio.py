"""A minimal MCP client over stdio (newline-delimited JSON-RPC 2.0), enough to call tools on a local server.

The user's TradingView bridge is a Node MCP server (``node src/server.js``); this class starts it as a child
process, performs the ``initialize`` handshake and exposes ``call_tool``. Every failure surfaces as an
``McpToolResult(is_error=True)`` or an exception the chart bridge already degrades on; nothing here blocks
a decision (calls have a timeout) and the child's stderr is discarded (it may echo chart text).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from app.core.logging import get_logger
from app.data.chart import McpToolResult

log = get_logger(__name__)
PROTOCOL_VERSION = "2024-11-05"


class McpError(Exception):
    pass


class StdioMcpClient:
    def __init__(
        self, command: Sequence[str], *, cwd: Path | None = None, timeout: float = 20.0
    ) -> None:
        self._command, self._cwd, self._timeout = list(command), cwd, timeout
        self._proc: asyncio.subprocess.Process | None = None
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._next = 0
        self._reader: asyncio.Task[None] | None = None
        self._start_lock = asyncio.Lock()
        self._call_lock = asyncio.Lock()  # one chart: tool calls must not interleave

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self) -> None:
        async with self._start_lock:
            if self.running:
                return
            try:
                self._proc = await asyncio.create_subprocess_exec(
                    *self._command,
                    cwd=self._cwd,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
            except (OSError, NotImplementedError) as exc:
                raise McpError(f"could not start the MCP server ({type(exc).__name__})") from None
            self._reader = asyncio.create_task(self._read_loop(self._proc))
            await self._request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "hnyzon", "version": "1"},
                },
            )
            await self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    async def stop(self) -> None:
        proc, self._proc = self._proc, None
        if self._reader is not None:
            self._reader.cancel()
            self._reader = None
        if proc is not None:
            if proc.stdin is not None:
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), 5)
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(McpError("the MCP server stopped"))
        self._pending.clear()

    async def _read_loop(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                ident = message.get("id") if isinstance(message, dict) else None
                fut = self._pending.pop(ident, None) if isinstance(ident, int) else None
                if fut is not None and not fut.done():
                    fut.set_result(message)
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(McpError("the MCP server closed the connection"))
            self._pending.clear()

    async def _send(self, message: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise McpError("the MCP server is not running")
        self._proc.stdin.write((json.dumps(message) + "\n").encode())
        await self._proc.stdin.drain()

    async def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self._next += 1
        ident = self._next
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[ident] = fut
        await self._send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params})
        try:
            reply = await asyncio.wait_for(fut, self._timeout)
        except TimeoutError:
            self._pending.pop(ident, None)
            raise McpError(f"the MCP server did not answer {method} in time") from None
        if "error" in reply:
            raise McpError(str(reply["error"].get("message", "MCP error"))[:200])
        result = reply.get("result")
        return result if isinstance(result, dict) else {}

    async def list_tools(self) -> list[str]:
        await self.start()
        result = await self._request("tools/list", {})
        return [str(t.get("name")) for t in result.get("tools", []) if isinstance(t, dict)]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> McpToolResult:
        async with self._call_lock:
            await self.start()
            result = await self._request("tools/call", {"name": name, "arguments": arguments})
        text = "".join(
            str(c.get("text", ""))
            for c in result.get("content", [])
            if isinstance(c, dict) and c.get("type") == "text"
        )
        data: Any = None
        if text:
            with contextlib.suppress(ValueError):
                data = json.loads(text)
        return McpToolResult(is_error=bool(result.get("isError")), data=data, text=text or None)
