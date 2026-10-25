"""Mutation sanity check for the risk engine (Module 3 DoD): flip one comparison / rounding rule at a time and
require the risk test-suite to FAIL. A mutation that survives means a rule is not really pinned by tests.

    uv run python scripts/mutation_check.py          # exits 1 if any mutation survives

Source files are always restored (even on Ctrl-C).
"""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RISK = ROOT / "backend" / "app" / "risk"


@dataclass(frozen=True)
class Mutation:
    name: str
    file: str
    old: str
    new: str


MUTATIONS = (
    Mutation("daily loss cap boundary", "rules.py", "if c.daily_loss >= cap:", "if c.daily_loss > cap:"),
    Mutation("weekly loss cap boundary", "rules.py", "if -c.perf.week_pnl >= cap:", "if -c.perf.week_pnl > cap:"),
    Mutation("drawdown cap boundary", "rules.py", "if drawdown_pct >= c.lim.max_drawdown_cap_pct:", "if drawdown_pct > c.lim.max_drawdown_cap_pct:"),
    Mutation("order rate boundary", "rules.py", "if c.perf.orders_last_minute >= c.lim.max_orders_per_minute:", "if c.perf.orders_last_minute > c.lim.max_orders_per_minute:"),
    Mutation("max open positions boundary", "rules.py", "if len(c.positions) >= c.lim.max_open_positions:", "if len(c.positions) > c.lim.max_open_positions:"),
    Mutation("kill switch ignored", "rules.py", "    if c.ks.engaged:\n        return veto(", "    if False:\n        return veto("),
    Mutation("stale account boundary", "rules.py", "if age > c.lim.max_account_age_seconds:", "if age >= c.lim.max_account_age_seconds:"),
    Mutation("size rounds UP instead of down", "sizing.py", "(value / step).to_integral_value(rounding=ROUND_FLOOR) * step", "(value / step).to_integral_value(rounding=ROUND_CEILING) * step"),
    Mutation("stop vs spread boundary", "rules.py", "return stop_distance >= spread * mult", "return stop_distance > spread * mult"),
    Mutation("confidence floor boundary", "engine.py", "if confidence < lim.confidence_floor:", "if confidence <= lim.confidence_floor:"),
    Mutation("liquidation guard boundary", "engine.py", "levels.stop_distance > allowed_stop", "levels.stop_distance >= allowed_stop"),
    Mutation("reduction ignored", "engine.py", "cut = quantize_size(size * limits.reduce_factor, spec)", "cut = quantize_size(size, spec)"),
    Mutation("hard cap removed", "limits.py", "return min(self.risk_pct, self.user_max_risk_pct, SYSTEM_HARD_CAP_RISK_PCT)", "return self.risk_pct * 2"),
)  # fmt: skip


def tests_pass() -> bool:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "backend/tests", "-k", "test_risk", "-x", "-q", "-p", "no:logging", "--timeout=120"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )  # fmt: skip
    return proc.returncode == 0


def main() -> int:
    if not tests_pass():
        print("baseline risk tests already fail; fix them first")
        return 2
    survivors: list[str] = []
    for m in MUTATIONS:
        path = RISK / m.file
        original = path.read_text(encoding="utf-8")
        if original.count(m.old) != 1:
            print(f"?? {m.name}: pattern not found exactly once in {m.file}")
            survivors.append(m.name + " (pattern)")
            continue
        try:
            path.write_text(original.replace(m.old, m.new), encoding="utf-8", newline="")
            killed = not tests_pass()
        finally:
            path.write_text(original, encoding="utf-8", newline="")
        print(f"{'killed  ' if killed else 'SURVIVED'} {m.name}")
        if not killed:
            survivors.append(m.name)
    print(f"{len(MUTATIONS) - len(survivors)}/{len(MUTATIONS)} mutations killed")
    return 1 if survivors else 0


if __name__ == "__main__":
    raise SystemExit(main())
