# Rule modules and their sandbox (FR-M5-03, FR-M5-05, FR-M5-07)

A **rule** is a small Python function that looks at the last completed bars and answers "buy", "sell" or nothing. It is a
*trigger source* exactly like a TradingView alert: its signal is deduplicated, budgeted, queued, judged by the AI (or passed
through in `rules_only` mode) and risk-checked. A rule never sees accounts, orders, brokers or the database, and it cannot
choose entry, stop or size - the risk engine does that.

```python
def evaluate(snapshot):                      # called once per completed bar
    closes = snapshot.closes()               # list[float]
    if len(closes) < 30:
        return None
    if closes[-1] > max(closes[-9:-1]):
        return Signal("buy", "closed above the 8-bar high")   # direction + a short reason (<= 300 chars)
    return None
```

`snapshot` offers `candles` (`time` ISO string, `open/high/low/close/volume`), `closes()`, `indicator(name)`, `instrument`,
`timeframe`, `session`, `spread`, `now`. Only **completed** bars are visible (the forming bar is never included), at most 500.
Three working examples ship in `backend/app/rules/examples/` (`ema_cross`, `rsi_threshold`, `session_breakout`).

## Where rules come from
* Hand-written source, stored as immutable versions (`rule_module`, append-only, `RuleRepository.add`).
* The **no-code builder** (`app/rules/builder.py`): a validated spec (indicator crosses, thresholds, UTC time windows) becomes rule
  source. No free text from the spec reaches the generated code, and the result still passes the same validation and sandbox.
* Bind a rule to a strategy with `StrategyConfig.rule = "<slug>"`; `RuleRunner.run_strategy` evaluates it once per bar
  (a marker in the key-value store makes a re-run of the same bar a no-op; a crashing rule is recorded and not retried that bar).

## The sandbox, layer by layer
| Layer | What it does | Where |
|---|---|---|
| 1. Static validation | rejects imports outside an allow-list (`math`, `statistics`, `decimal`, `datetime`, `itertools`, `functools`, `collections`, `dataclasses`, `typing`, `enum`, `fractions`, `numbers`, `operator`, `bisect`, `heapq`, `random`), dunder/private attribute access, `eval`/`exec`/`open`/`getattr`/`type`/..., oversized source, a missing or wrongly shaped `evaluate` | `sandbox.validate_source` |
| 2. Separate process | the rule runs in `python -I rule_worker.py` (stdlib only, no access to the platform's modules, secrets or database), with a cleaned environment | `sandbox.RuleSandbox._execute` |
| 3. Restricted builtins | the rule's globals contain an allow-listed set of builtins and a guarded `__import__` | `rule_worker._restricted_builtins` |
| 4. Audit hook (PEP 578) | blocks `open`, sockets, subprocess/exec, `os.*` mutation, `ctypes`, non-allow-listed imports - even if layers 1-3 were bypassed | `rule_worker._install_audit_hook` |
| 5. Resource limits | CPU seconds, address space and file size via `resource` rlimits (POSIX) | `rule_worker._limit_resources` |
| 6. Wall-clock kill | the parent kills the process after `timeout_seconds` and reports `timed_out` | `RuleSandbox` |
| 7. Output contract | at most 64 KiB of output, parsed as `None` or `{direction, reason}`; anything else is an error | `RuleSandbox` |

Tests (`tests/test_rules_sandbox.py`) attack each layer separately: the worker's defences are exercised **without** static
validation (`_execute`) so layer 4 holds on its own; they check that a rule cannot open a file or a socket, cannot import `os`,
cannot read environment secrets, cannot loop forever, and cannot allocate without bound.

## Honest limits
* On **Windows** the POSIX rlimits (layer 5) do not exist; layers 1-4, 6 and 7 still apply and one test is skipped there.
* A same-host subprocess is a strong guard against mistakes and casual abuse, **not** a security boundary against a determined
  attacker with arbitrary code execution. Before accepting rules from strangers (SaaS, PRD Phase 2) run the worker in an
  OS-level sandbox: a container with no network and a read-only filesystem, gVisor/Firecracker, or a separate low-privilege
  service account. `FR-M5-05` is "P0 before Phase 2" for exactly this reason.
* Rules are Python floats, not `Decimal`: they decide *whether* to signal, never a price or a size.
