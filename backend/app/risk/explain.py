"""``python -m app.risk.explain fixture.json`` prints the reason chain for a stored scenario.

Fixture shape: {"inputs": <RiskInputs JSON>, "limits": <RiskLimits JSON, optional>}.
Exit code 0 = approve/reduce, 3 = veto, 2 = bad fixture. Handy for support ("why was this trade blocked?").
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from app.risk.engine import RULESET_VERSION, assess
from app.risk.inputs import RiskInputs
from app.risk.limits import RiskLimits

MARK = {"pass": "ok    ", "note": "note  ", "reduce": "REDUCE", "veto": "VETO  "}


def render(decision_json: dict) -> str:  # type: ignore[type-arg]
    lines = [
        f"ruleset {decision_json['ruleset_version']}  action={decision_json['action'].upper()}"
    ]
    for r in decision_json["reasons"]:
        lines.append(f"  [{MARK[r['outcome']]}] {r['rule']}: {r['detail']}")
    if decision_json["action"] != "veto":
        lines.append(
            f"  => size {decision_json['size']} entry {decision_json['entry_price']} sl {decision_json['sl']} "
            f"tp {decision_json['tp']} risk {decision_json['risk_amount']} ({decision_json['risk_pct_used']}%) "
            f"manual_confirm={decision_json['requires_manual_confirm']}"
        )
    if decision_json["pause_strategy"]:
        lines.append("  => PAUSE the strategy (drawdown cap)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m app.risk.explain <fixture.json>", file=sys.stderr)
        return 2
    try:
        data = json.loads(Path(args[0]).read_text(encoding="utf-8"))
        inputs = RiskInputs.model_validate(data["inputs"])
        limits = RiskLimits.model_validate(data.get("limits", {}))
    except (OSError, ValueError, KeyError) as exc:
        print(f"cannot load fixture: {exc}", file=sys.stderr)
        return 2
    decision = assess(inputs, limits, RULESET_VERSION)
    print(render(json.loads(decision.model_dump_json())))
    return 3 if decision.action.value == "veto" else 0


if __name__ == "__main__":  # pragma: no cover - thin CLI entry point
    raise SystemExit(main())
