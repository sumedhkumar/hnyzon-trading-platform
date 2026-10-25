"""FR-M5-03/05: user rules run in a separate, limited process; they cannot touch the network, disk, other modules or the host."""

from __future__ import annotations

import sys
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.core.models import Candle, Indicator, MarketSnapshot
from app.rules.repository import EXAMPLES_DIR
from app.rules.sandbox import MAX_BARS, RuleSandbox, snapshot_payload, validate_source

D = Decimal
NOW = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)


def snap(
    closes: list[float],
    *,
    session: str | None = "london",
    highs: list[float] | None = None,
    lows: list[float] | None = None,
) -> MarketSnapshot:
    n = len(closes)
    candles = tuple(
        Candle(time=NOW - timedelta(minutes=15 * (n - i)), open=D(str(closes[i])), high=D(str(highs[i] if highs else closes[i] + 0.5)),
               low=D(str(lows[i] if lows else closes[i] - 0.5)), close=D(str(closes[i])), volume=D(10))
        for i in range(n)
    )  # fmt: skip
    return MarketSnapshot(instrument="XAUUSD", timeframe="M15", generated_at=NOW, source="t", candles=candles, session=session, spread=D("0.04"),
                          indicators=(Indicator(name="atr14", value=D("1.5")),))  # fmt: skip


SANDBOX = RuleSandbox(timeout_seconds=10.0)


def leak_file() -> Path:
    return Path("leak.txt")


# ---- static validation ----------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", sorted(p.name for p in EXAMPLES_DIR.glob("*.rule")))
def test_the_bundled_examples_are_valid(name: str) -> None:
    assert validate_source((EXAMPLES_DIR / name).read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    ("source", "needle"),
    [
        ("import os\ndef evaluate(s): return None", "import of 'os'"),
        ("import socket\ndef evaluate(s): return None", "import of 'socket'"),
        ("import subprocess\ndef evaluate(s): return None", "subprocess"),
        ("from os import path\ndef evaluate(s): return None", "import from 'os'"),
        ("from . import x\ndef evaluate(s): return None", "import from"),
        ("def evaluate(s): return open('/etc/passwd').read()", "'open'"),
        ("def evaluate(s): return eval('1+1')", "'eval'"),
        ("def evaluate(s): exec('x=1')", "'exec'"),
        ("def evaluate(s): return getattr(s, 'candles')", "'getattr'"),
        ("def evaluate(s): return s.__class__", "private attribute '__class__'"),
        ("def evaluate(s): return s._private", "private attribute '_private'"),
        ("def evaluate(s): return type(s)", "'type'"),
        ("def evaluate(s): return __import__('os')", "'__import__'"),
        ("x = 1\ndef other(s): return None", "must define evaluate"),
        ("def evaluate(): return None", "exactly one argument"),
        ("def evaluate(a, b): return None", "exactly one argument"),
        ("def evaluate(s:\n  return None", "syntax error"),
        ("g = 1\ndef evaluate(s):\n    global g\n    return None", "Global"),
        ("async def evaluate(s): return None", "AsyncFunctionDef"),
        pytest.param(
            "def evaluate(s): return None\n" + "x = 1\n" * 6000, "characters", id="too-large"
        ),
    ],
)
def test_unsafe_or_malformed_rules_are_rejected_before_they_run(source: str, needle: str) -> None:
    problems = validate_source(source)
    assert problems and any(needle in p for p in problems), problems


# ---- the examples do what they say --------------------------------------------------------------------------------------
def example(name: str) -> str:
    return (EXAMPLES_DIR / f"{name}.rule").read_text(encoding="utf-8")


async def test_ema_cross_fires_on_the_bar_where_the_averages_cross() -> None:
    falling = [100 - i * 0.5 for i in range(40)]
    up = falling + [falling[-1] + 4 * (j + 1) for j in range(6)]
    results = [await SANDBOX.run(example("ema_cross"), snap(up[: 40 + k])) for k in range(7)]
    signals = [r.signal.direction if r.signal else None for r in results]
    assert "buy" in signals and signals[0] is None and all(r.ok for r in results)
    rising = [100 + i * 0.5 for i in range(40)]
    down = rising + [rising[-1] - 4 * (j + 1) for j in range(6)]
    sells = [
        (await SANDBOX.run(example("ema_cross"), snap(down[: 40 + k]))).signal for k in range(7)
    ]
    assert any(s and s.direction == "sell" for s in sells)
    short = await SANDBOX.run(example("ema_cross"), snap([100.0] * 10))
    assert short.ok and short.signal is None


async def test_rsi_threshold_signals_when_leaving_an_extreme() -> None:
    drop = [100 - i for i in range(30)]
    bounce = [*drop, drop[-1] + 6]
    r = await SANDBOX.run(example("rsi_threshold"), snap(bounce))
    assert (
        r.ok
        and r.signal is not None
        and r.signal.direction == "buy"
        and "oversold" in r.signal.reason
    )
    flat = await SANDBOX.run(example("rsi_threshold"), snap([100.0 + (i % 2) for i in range(40)]))
    assert flat.ok and flat.signal is None
    tiny = await SANDBOX.run(example("rsi_threshold"), snap([100.0] * 5))
    assert tiny.ok and tiny.signal is None


async def test_session_breakout_needs_an_active_session_and_a_close_beyond_the_range() -> None:
    base = [100.0] * 20
    up = await SANDBOX.run(example("session_breakout"), snap([*base, 105.0]))
    assert up.signal is not None and up.signal.direction == "buy"
    down = await SANDBOX.run(example("session_breakout"), snap([*base, 95.0]))
    assert down.signal is not None and down.signal.direction == "sell"
    asleep = await SANDBOX.run(
        example("session_breakout"), snap([*base, 105.0], session="off_hours")
    )
    assert asleep.ok and asleep.signal is None
    inside = await SANDBOX.run(example("session_breakout"), snap([*base, 100.2]))
    assert inside.ok and inside.signal is None


async def test_a_rule_may_return_a_plain_dict_or_none() -> None:
    as_dict = await SANDBOX.run(
        'def evaluate(s):\n    return {"direction": "sell", "reason": "dict form"}', snap([1.0] * 5)
    )
    assert (
        as_dict.signal is not None
        and as_dict.signal.direction == "sell"
        and as_dict.signal.reason == "dict form"
    )
    nothing = await SANDBOX.run("def evaluate(s):\n    return None", snap([1.0] * 5))
    assert nothing.ok and nothing.signal is None and nothing.duration_ms >= 0


async def test_rules_see_only_plain_data() -> None:
    src = (
        "def evaluate(s):\n"
        "    assert s.instrument == 'XAUUSD' and s.timeframe == 'M15' and s.session == 'london' and s.spread == 0.04\n"
        "    assert s.indicator('atr14') == 1.5 and s.indicator('nope') is None\n"
        "    assert len(s.candles) == 12 and isinstance(s.candles[-1].close, float) and s.closes()[-1] == s.candles[-1].close\n"
        "    return Signal('buy', 'x' * 1000)\n"
    )
    r = await SANDBOX.run(src, snap([float(i + 1) for i in range(12)]))
    assert r.ok and r.signal is not None and len(r.signal.reason) == 300  # reasons are bounded


def test_snapshots_are_capped_to_the_most_recent_bars() -> None:
    payload = snapshot_payload(snap([1.0 + i / 10 for i in range(MAX_BARS + 50)]))
    assert len(payload["candles"]) == MAX_BARS  # type: ignore[arg-type]


# ---- what a rule that bypassed the static check STILL cannot do ----------------------------------------------------------------
async def unchecked(source: str):  # type: ignore[no-untyped-def]
    return await SANDBOX._execute(source, snap([1.0] * 5))


async def test_there_is_no_network_even_if_the_rule_imports_socket() -> None:
    r = await unchecked(
        "import socket\ndef evaluate(s):\n    socket.socket().connect(('93.184.216.34', 80))\n"
    )
    assert not r.ok and "not allowed" in (r.error or "")  # the guarded __import__ refuses it


async def test_the_audit_hook_stops_a_rule_that_smuggles_in_real_builtins() -> None:
    escape = (
        "def evaluate(s):\n"
        "    real = len.__self__\n"  # the genuine builtins module, reachable from any builtin function
        "    real.open('leak.txt', 'w').write('x')\n"
    )
    r = await unchecked(escape)
    assert not r.ok and "blocked: open" in (r.error or "")
    assert not leak_file().exists()


async def test_a_smuggled_import_of_os_is_blocked_at_the_interpreter_level() -> None:
    r = await unchecked("def evaluate(s):\n    len.__self__.__import__('os').listdir('.')\n")
    assert not r.ok and "blocked" in (
        r.error or ""
    )  # os is already loaded, so its own audit events stop listdir
    r2 = await unchecked(
        "def evaluate(s):\n    len.__self__.__import__('subprocess').run(['whoami'])\n"
    )
    assert not r2.ok and "blocked: import of 'subprocess'" in (r2.error or "")


async def test_a_smuggled_socket_is_blocked_too() -> None:
    r = await unchecked("def evaluate(s):\n    len.__self__.__import__('socket')\n")
    assert not r.ok and "blocked" in (r.error or "")


async def test_the_rule_cannot_see_the_parent_environment() -> None:
    r = await unchecked(
        "def evaluate(s):\n    return Signal('buy', ','.join(sorted(len.__self__.__import__('os').environ)))\n"
    )
    assert r.signal is not None
    leaked = {k for k in r.signal.reason.split(",") if k}
    assert leaked <= {"SYSTEMROOT"}, (
        leaked
    )  # no keys, tokens, proxies or search paths survive the clean environment


async def test_allowed_modules_work_and_dangerous_builtins_are_absent() -> None:
    ok = await unchecked(
        "import math, statistics, decimal\ndef evaluate(s):\n    return Signal('buy' if math.sqrt(16) == 4 and statistics.mean([1, 3]) == 2 else 'sell', 'm')\n"
    )
    assert ok.signal is not None and ok.signal.direction == "buy"
    for body in (
        "open('x')",
        "eval('1')",
        "exec('1')",
        "compile('1','x','eval')",
        "input()",
        "getattr(s, 'x')",
        "print('x')",
    ):
        r = await unchecked(f"def evaluate(s):\n    {body}\n")
        assert not r.ok and "NameError" in (r.error or ""), body


async def test_an_infinite_loop_is_killed_at_the_deadline() -> None:
    quick = RuleSandbox(timeout_seconds=1.0)
    started = time.perf_counter()
    r = await quick.run("def evaluate(s):\n    while True:\n        pass\n", snap([1.0] * 5))
    assert r.timed_out and "killed" in (r.error or "") and time.perf_counter() - started < 8


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="address-space limits need POSIX resource limits (see docs/rules-sandbox.md)",
)
async def test_a_memory_bomb_hits_the_address_space_limit() -> None:
    r = await RuleSandbox(timeout_seconds=10.0, memory_mb=128).run(
        "def evaluate(s):\n    x = [0] * (10 ** 9)\n    return None\n", snap([1.0] * 5)
    )
    assert not r.ok and ("MemoryError" in (r.error or "") or "abnormally" in (r.error or ""))


async def test_bad_return_values_are_errors_not_signals() -> None:
    for body, needle in (
        ("return 42", "TypeError"),
        ("return {'direction': 'hold'}", "ValueError"),
        ("return Signal('long')", "ValueError"),
        ("raise ValueError('boom')", "ValueError: boom"),
        ("return 1 / 0", "ZeroDivisionError"),
    ):
        r = await SANDBOX.run(f"def evaluate(s):\n    {body}\n", snap([1.0] * 5))
        assert not r.ok and needle in (r.error or ""), (body, r.error)
        assert r.signal is None


async def test_a_rule_that_crashes_the_interpreter_is_contained() -> None:
    r = await unchecked(
        "def evaluate(s):\n    len.__self__.exit\n"
    )  # attribute exists on builtins; nothing escapes
    assert r.signal is None
    r2 = await unchecked(
        "def evaluate(s):\n    raise SystemExit(3)\n"
    )  # BaseException: reported, not propagated
    assert not r2.ok and "SystemExit" in (r2.error or "")


async def test_validation_errors_come_back_as_results_not_exceptions() -> None:
    r = await SANDBOX.run("import os\ndef evaluate(s): return None", snap([1.0] * 5))
    assert not r.ok and r.error is not None and r.error.startswith("rejected before running")


# ---- no-code builder (FR-M5-07) ----------------------------------------------------------------------------------
async def test_a_cross_built_without_code_signals_like_the_hand_written_rule() -> None:
    from app.rules.builder import Cross, Indicator, RuleSpec, build_rule

    spec = RuleSpec(
        entries=[Cross(fast=Indicator(kind="ema", period=3), slow=Indicator(kind="ema", period=8))]
    )
    source = build_rule(spec)
    assert validate_source(source) == [] and "EMA(3) crossed above EMA(8)" in source
    falling = [100.0 - i * 0.5 for i in range(30)]
    result = await SANDBOX.run(source, snap([*falling, falling[-1] + 9]))
    assert result.ok and result.signal is not None and result.signal.direction == "buy"
    flat = await SANDBOX.run(source, snap([100.0] * 40))
    assert flat.ok and flat.signal is None
    short = await SANDBOX.run(source, snap([100.0] * 5))
    assert short.ok and short.signal is None  # not enough bars yet


async def test_threshold_and_time_filters_compose() -> None:
    from app.rules.builder import Indicator, RuleSpec, Threshold, TimeWindow, build_rule

    spec = RuleSpec(
        entries=[
            Threshold(indicator=Indicator(kind="rsi", period=14), op="<", value=30, direction="buy")
        ],
        filters=[TimeWindow(start_hour=0, end_hour=24)],
    )
    source = build_rule(spec)
    assert validate_source(source) == []
    selloff = [100.0 - i * 0.5 for i in range(60)]
    hit = await SANDBOX.run(source, snap(selloff))
    assert (
        hit.ok
        and hit.signal is not None
        and hit.signal.direction == "buy"
        and "RSI(14) < 30" in hit.signal.reason
    )
    closed = RuleSpec(
        entries=spec.entries, filters=[TimeWindow(start_hour=0, end_hour=1)]
    )  # the snapshot's last bar is not in 00-01 UTC
    blocked = await SANDBOX.run(build_rule(closed), snap(selloff))
    assert blocked.ok and blocked.signal is None


def test_the_builder_refuses_nonsense_and_never_embeds_free_text() -> None:
    from pydantic import ValidationError

    from app.rules.builder import BuilderError, Cross, Indicator, RuleSpec, TimeWindow, build_rule

    with pytest.raises(ValidationError):
        RuleSpec(entries=[])
    with pytest.raises(ValidationError):
        Indicator(kind="ema", period=0)
    with pytest.raises(ValidationError):
        Indicator(kind="__import__('os')", period=3)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        RuleSpec.model_validate(
            {
                "entries": [
                    {
                        "type": "cross",
                        "fast": {"kind": "ema", "period": 3},
                        "slow": {"kind": "ema", "period": 8},
                        "code": "import os",
                    }
                ]
            }
        )
    cross = Cross(fast=Indicator(kind="sma", period=2), slow=Indicator(kind="close"))
    with pytest.raises(BuilderError, match="end_hour after start_hour"):
        build_rule(RuleSpec(entries=[cross], filters=[TimeWindow(start_hour=10, end_hour=10)]))
    assert "close crossed above" in build_rule(
        RuleSpec(entries=[cross])
    ) or "SMA(2) crossed" in build_rule(RuleSpec(entries=[cross]))
