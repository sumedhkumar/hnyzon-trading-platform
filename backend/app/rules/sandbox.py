"""Run user rule modules safely (FR-M5-03/05): static validation, then execution in a separate, limited process.

``validate_source`` rejects code that cannot possibly be a pure signal function (imports outside the allow-list, dunder
access, ``eval``/``exec``/``open``..., oversized source). ``RuleSandbox.run`` then executes the rule in
``rule_worker.py`` under ``python -I`` with resource limits, an audit hook and a hard wall-clock kill. A rule can only ever
return ``None`` or a direction + short reason; it has no handle on accounts, brokers, orders or the database.
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app.core.models import MarketSnapshot
from app.data.providers.base import timeframe_delta
from app.rules.rule_worker import ALLOWED_IMPORTS, SAFE_BUILTIN_NAMES

WORKER = Path(__file__).with_name("rule_worker.py")
MAX_SOURCE_CHARS = 20_000
MAX_OUTPUT_BYTES = 64 * 1024
MAX_BARS = 500
BANNED_NAMES = frozenset({
    "eval", "exec", "compile", "open", "__import__", "input", "breakpoint", "globals", "locals", "vars", "getattr", "setattr",
    "delattr", "memoryview", "help", "dir", "exit", "quit", "type", "object", "super", "classmethod", "staticmethod", "property",
})  # fmt: skip


@dataclass(frozen=True)
class RuleSignal:
    direction: str  # buy | sell
    reason: str


@dataclass(frozen=True)
class SandboxResult:
    signal: RuleSignal | None
    error: str | None = None
    timed_out: bool = False
    duration_ms: int = 0

    @property
    def ok(self) -> bool:
        return self.error is None


def _clean_env() -> dict[str, str]:
    """Windows needs SYSTEMROOT to start Python at all; nothing else from the parent environment is passed on."""
    return {"SYSTEMROOT": os.environ.get("SYSTEMROOT", "")} if sys.platform == "win32" else {}


def validate_source(source: str) -> list[str]:
    """Static problems with a rule's source; an empty list means it may be stored and run."""
    problems: list[str] = []
    if len(source) > MAX_SOURCE_CHARS:
        return [f"source is {len(source)} characters; the cap is {MAX_SOURCE_CHARS}"]
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [f"syntax error on line {exc.lineno}: {exc.msg}"]
    defines_evaluate = False
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "evaluate":
            defines_evaluate = True
            if len(node.args.args) != 1:
                problems.append("evaluate must take exactly one argument: evaluate(snapshot)")
        if isinstance(node, ast.Import):
            problems += [
                f"import of '{a.name}' is not allowed"
                for a in node.names
                if a.name.split(".")[0] not in ALLOWED_IMPORTS
            ]
        elif isinstance(node, ast.ImportFrom):
            if node.level or (node.module or "").split(".")[0] not in ALLOWED_IMPORTS:
                problems.append(f"import from '{node.module}' is not allowed")
        elif isinstance(node, ast.Name) and node.id in BANNED_NAMES:
            problems.append(f"use of '{node.id}' is not allowed")
        elif isinstance(node, ast.Attribute) and (
            node.attr.startswith("__") or node.attr.startswith("_")
        ):
            problems.append(f"access to private attribute '{node.attr}' is not allowed")
        elif isinstance(node, (ast.Global, ast.Nonlocal, ast.AsyncFunctionDef, ast.Await)):
            problems.append(f"{type(node).__name__} is not allowed")
    if not defines_evaluate:
        problems.append("the rule must define evaluate(snapshot)")
    return list(dict.fromkeys(problems))


def snapshot_payload(snapshot: MarketSnapshot) -> dict[str, object]:
    """Completed bars only (the snapshot builder already drops the forming bar), as plain JSON-able data."""
    bars = snapshot.candles[-MAX_BARS:]
    return {
        "instrument": snapshot.instrument, "timeframe": snapshot.timeframe, "session": snapshot.session,
        "now": snapshot.generated_at.isoformat(), "spread": float(snapshot.spread) if snapshot.spread is not None else None,
        "candles": [[c.time.isoformat(), float(c.open), float(c.high), float(c.low), float(c.close), float(c.volume)] for c in bars],
        "indicators": {i.name: float(i.value) for i in snapshot.indicators},
    }  # fmt: skip


class RuleSandbox:
    def __init__(
        self, *, timeout_seconds: float = 3.0, cpu_seconds: int = 2, memory_mb: int = 256
    ) -> None:
        self._timeout, self._cpu, self._mem = timeout_seconds, cpu_seconds, memory_mb

    def _command(self) -> tuple[list[str], dict[str, str]]:
        """How the worker process is started. A subclass may start it somewhere else (``app.rules.isolation``)."""
        return [sys.executable, "-I", str(WORKER)], _clean_env()

    async def run(self, source: str, snapshot: MarketSnapshot) -> SandboxResult:
        problems = validate_source(source)
        if problems:
            return SandboxResult(None, error="rejected before running: " + "; ".join(problems[:3]))
        return await self._execute(source, snapshot)

    async def _execute(self, source: str, snapshot: MarketSnapshot) -> SandboxResult:
        """Run WITHOUT static validation: the worker's own defences must hold on their own (tests call this directly)."""
        request = json.dumps(
            {
                "source": source,
                "snapshot": snapshot_payload(snapshot),
                "limits": {"cpu_seconds": self._cpu, "memory_mb": self._mem},
            }
        )
        loop = asyncio.get_running_loop()
        started = loop.time()
        argv, env = self._command()
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, env=env,  # no keys, no proxies, no search paths
        )  # fmt: skip
        try:
            out, _ = await asyncio.wait_for(proc.communicate(request.encode()), self._timeout)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return SandboxResult(
                None,
                error=f"the rule exceeded {self._timeout:g}s and was killed",
                timed_out=True,
                duration_ms=int((loop.time() - started) * 1000),
            )
        elapsed = int((loop.time() - started) * 1000)
        if len(out) > MAX_OUTPUT_BYTES:
            return SandboxResult(
                None, error="the rule produced too much output", duration_ms=elapsed
            )
        try:
            data = json.loads(out.decode().strip().splitlines()[-1])
        except (ValueError, IndexError):
            return SandboxResult(
                None,
                error=f"the rule process ended abnormally (exit {proc.returncode})",
                duration_ms=elapsed,
            )
        if not data.get("ok"):
            return SandboxResult(
                None, error=str(data.get("error", "unknown error"))[:300], duration_ms=elapsed
            )
        sig = data.get("signal")
        if sig is None:
            return SandboxResult(None, duration_ms=elapsed)
        if sig.get("direction") not in ("buy", "sell"):
            return SandboxResult(
                None, error="the rule returned an invalid direction", duration_ms=elapsed
            )
        return SandboxResult(
            RuleSignal(sig["direction"], str(sig.get("reason", ""))[:300]), duration_ms=elapsed
        )


def bar_close_time(snapshot: MarketSnapshot) -> datetime:
    """The close time of the newest completed bar: the rule's dedupe identity (one signal per bar)."""
    last = snapshot.candles[-1]
    return last.time + timeframe_delta(snapshot.timeframe)


_ = SAFE_BUILTIN_NAMES  # documented contract: the sandbox exposes exactly these builtins
