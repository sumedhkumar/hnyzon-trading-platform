"""Sandbox worker process for user rule modules (FR-M5-03/05). STDLIB ONLY - it runs under ``python -I`` in its own process.

Protocol: one JSON object on stdin ``{"source": str, "snapshot": {...}, "limits": {...}}``, one JSON line on stdout:
``{"ok": true, "signal": null | {"direction": "buy"|"sell", "reason": str}}`` or ``{"ok": false, "error": str}``.

Defences (defence in depth; the process boundary and the parent's kill timer are the real walls):
1. resource limits on POSIX (CPU seconds, address space, no new processes, few open files);
2. a restricted ``__builtins__`` (no ``open``/``eval``/``exec``/``compile``/``getattr``...) and an allow-listed ``__import__``;
3. a PEP 578 audit hook, installed before the rule runs and impossible to remove, that raises on sockets, file opens,
   subprocess/exec/fork, ctypes, filesystem mutation, and imports outside the allow-list.
Everything the rule may need is pre-imported BEFORE the hook is installed, so legitimate code never touches the disk.
HONEST LIMIT: this isolates a *self-hosted* user's own code. Multi-tenant SaaS must add OS-level isolation (container/gVisor/
Firecracker per tenant, no network namespace) - see docs/rules-sandbox.md.
"""

from __future__ import annotations

import builtins
import json
import sys
from typing import Any

ALLOWED_IMPORTS = (
    "math", "statistics", "decimal", "datetime", "itertools", "functools", "collections", "dataclasses", "typing", "enum",
    "fractions", "numbers", "operator", "bisect", "heapq", "random",
)  # fmt: skip
SAFE_BUILTIN_NAMES = [
    "abs",
    "all",
    "any",
    "bin",
    "bool",
    "bytes",
    "callable",
    "chr",
    "complex",
    "dict",
    "divmod",
    "enumerate",
    "filter",
    "float",
    "format",
    "frozenset",
    "hash",
    "hex",
    "int",
    "isinstance",
    "issubclass",
    "iter",
    "len",
    "list",
    "map",
    "max",
    "min",
    "next",
    "oct",
    "ord",
    "pow",
    "range",
    "repr",
    "reversed",
    "round",
    "set",
    "slice",
    "sorted",
    "str",
    "sum",
    "tuple",
    "zip",
    "True",
    "False",
    "None",
    "Exception",
    "ValueError",
    "TypeError",
    "KeyError",
    "IndexError",
    "ZeroDivisionError",
    "ArithmeticError",
    "StopIteration",
    "AssertionError",
    "NotImplementedError",
    "RuntimeError",
    "OverflowError",
    "LookupError",
]
BLOCKED_AUDIT_PREFIXES = (
    "socket.", "subprocess.", "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.fork", "os.forkpty", "os.kill",
    "os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.listdir", "os.scandir", "os.chdir", "os.chmod", "os.chown",
    "os.symlink", "os.link", "os.truncate", "os.putenv", "os.unsetenv", "ctypes.", "shutil.", "tempfile.", "urllib.", "http.",
    "ftplib.", "smtplib.", "webbrowser.", "pty.", "mmap.", "sqlite3.", "multiprocessing.", "winreg.", "msvcrt.", "resource.setrlimit",
    "sys.setprofile", "sys.settrace", "code.", "compile", "exec",
)  # fmt: skip


class Bar:
    __slots__ = ("close", "high", "low", "open", "time", "volume")

    def __init__(self, t: str, o: float, h: float, low: float, c: float, v: float) -> None:
        self.time, self.open, self.high, self.low, self.close, self.volume = t, o, h, low, c, v


class Snapshot:
    """What a rule can see: completed bars only, plus the indicators the platform computed."""

    def __init__(self, raw: dict) -> None:  # type: ignore[type-arg]
        self.instrument: str = raw["instrument"]
        self.timeframe: str = raw["timeframe"]
        self.session: str | None = raw.get("session")
        self.now: str = raw["now"]
        self.spread: float | None = raw.get("spread")
        self.candles = [Bar(*b) for b in raw["candles"]]
        self.indicators: dict[str, float] = dict(raw.get("indicators", {}))

    def closes(self) -> list[float]:
        return [b.close for b in self.candles]

    def indicator(self, name: str) -> float | None:
        return self.indicators.get(name)


class Signal:
    def __init__(self, direction: str, reason: str = "") -> None:
        if direction not in ("buy", "sell"):
            raise ValueError("direction must be 'buy' or 'sell'")
        self.direction, self.reason = direction, str(reason)[:300]


def _limit_resources(limits: dict) -> None:  # type: ignore[type-arg]
    try:
        resource: Any = __import__("resource")
    except ImportError:  # Windows: the parent's kill timer is the only CPU limit
        return
    cpu = int(limits.get("cpu_seconds", 2))
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
    mem = int(limits.get("memory_mb", 256)) * 1024 * 1024
    resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
    resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
    resource.setrlimit(resource.RLIMIT_NOFILE, (16, 16))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))


def _install_audit_hook(own_code: object) -> None:
    allowed = set(ALLOWED_IMPORTS)

    def hook(event: str, args: tuple) -> None:  # type: ignore[type-arg]
        if event == "import":
            name = str(args[0]).split(".")[0]
            if name not in allowed and name not in ("__main__", "builtins"):
                raise RuntimeError(f"blocked: import of '{name}'")
            return
        if event == "exec" and args and args[0] is own_code:
            return  # the one exec this worker performs itself, on the already-compiled rule
        if event == "open" or event.startswith(BLOCKED_AUDIT_PREFIXES):
            raise RuntimeError(f"blocked: {event}")

    sys.addaudithook(hook)


def _restricted_builtins() -> dict:  # type: ignore[type-arg]
    safe = {name: getattr(builtins, name) for name in SAFE_BUILTIN_NAMES if hasattr(builtins, name)}
    real_import = builtins.__import__

    def guarded_import(name, globals=None, locals=None, fromlist=(), level=0):  # type: ignore[no-untyped-def]
        if level != 0 or name.split(".")[0] not in ALLOWED_IMPORTS:
            raise ImportError(f"import of '{name}' is not allowed in a rule")
        return real_import(name, globals, locals, fromlist, level)

    safe["__import__"] = guarded_import
    safe["__build_class__"] = builtins.__build_class__  # classes/dataclasses are fine
    safe["__name__"] = "rule"
    return safe


def main() -> int:
    payload = json.loads(sys.stdin.read())
    snapshot = Snapshot(payload["snapshot"])
    limits = payload.get("limits", {})
    for (
        module
    ) in ALLOWED_IMPORTS:  # warm everything BEFORE the hook so no file is ever opened afterwards
        __import__(module)
    code = compile(payload["source"], "<rule>", "exec")
    _limit_resources(limits)
    _install_audit_hook(code)
    namespace: dict = {"__builtins__": _restricted_builtins(), "Signal": Signal}  # type: ignore[type-arg]
    try:
        exec(code, namespace)  # noqa: S102 - this IS the sandbox
        fn = namespace.get("evaluate")
        if not callable(fn):
            raise RuntimeError("the rule must define evaluate(snapshot)")
        out = fn(snapshot)
        if out is None:
            result: dict = {"ok": True, "signal": None}  # type: ignore[type-arg]
        elif isinstance(out, Signal):
            result = {"ok": True, "signal": {"direction": out.direction, "reason": out.reason}}
        elif isinstance(out, dict):
            sig = Signal(str(out.get("direction")), str(out.get("reason", "")))
            result = {"ok": True, "signal": {"direction": sig.direction, "reason": sig.reason}}
        else:
            raise TypeError("evaluate must return None, a Signal or a dict")
    except BaseException as exc:
        result = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
    sys.stdout.write(json.dumps(result) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
