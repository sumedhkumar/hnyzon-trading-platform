"""Requirements traceability: every PRD functional requirement -> status, the code that implements it, the tests that prove it.

    uv run python scripts/traceability.py            # validate docs/traceability.yml against ../PRD.md and the repository
    uv run python scripts/traceability.py --write    # also regenerate docs/TRACEABILITY.md
    uv run python scripts/traceability.py --check    # fail if docs/TRACEABILITY.md is out of date (CI)

``docs/traceability.yml`` is the single source: one entry per ``FR-Mx-yy`` in the PRD. The validator refuses: a requirement without an entry,
an entry for an id the PRD does not define, a status outside {done, partial, human, deferred}, a ``done``/``partial`` entry with no code file or no test,
any referenced file that does not exist, any ``path::test_name`` whose test is not defined in that file, and ``partial``/``human``/``deferred``
entries without a note saying exactly what is missing. Statuses mean:

* **done** - built, and proven by automated tests that run offline;
* **partial** - built and tested, with a stated limit (usually: not verified against the real external service);
* **human** - the remaining work is for people (counsel, penetration testers, operators), listed in the note;
* **deferred** - consciously not built yet, with the reason.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PRD = ROOT.parent / "PRD.md"
SOURCE = ROOT / "docs" / "traceability.yml"
TARGET = ROOT / "docs" / "TRACEABILITY.md"
STATUSES = ("done", "partial", "human", "deferred")
FR_ROW = re.compile(r"\|\s*(FR-M\d+-\d+)\s*\|\s*(.*?)\s*\|\s*(P\d[^|]*?)\s*\|")


@dataclass(frozen=True)
class Requirement:
    id: str
    text: str
    priority: str


def prd_requirements(prd: Path = PRD) -> list[Requirement]:
    found: dict[str, Requirement] = {}
    for line in prd.read_text(encoding="utf-8").splitlines():
        match = FR_ROW.match(line)
        if match:
            text = re.sub(r"[*`]", "", match.group(2))
            found[match.group(1)] = Requirement(match.group(1), text, match.group(3).strip())
    return list(found.values())


def _test_defined(path: Path, name: str) -> bool:
    return (
        re.search(
            rf"^\s*(async\s+)?def {re.escape(name)}\b",
            path.read_text(encoding="utf-8"),
            re.MULTILINE,
        )
        is not None
    )


def validate(
    entries: dict[str, dict], requirements: list[Requirement], root: Path = ROOT
) -> list[str]:  # type: ignore[type-arg]
    problems: list[str] = []
    ids = {r.id for r in requirements}
    for missing in sorted(ids - set(entries)):
        problems.append(f"{missing}: no entry")
    for extra in sorted(set(entries) - ids):
        problems.append(f"{extra}: the PRD does not define this requirement")
    for rid, entry in entries.items():
        if rid not in ids:
            continue
        status = entry.get("status")
        if status not in STATUSES:
            problems.append(f"{rid}: status must be one of {STATUSES}, got {status!r}")
            continue
        if not str(entry.get("summary", "")).strip():
            problems.append(f"{rid}: a one-line summary of how it is met is required")
        files, tests = entry.get("files") or [], entry.get("tests") or []
        if status in ("done", "partial") and (not files or not tests):
            problems.append(f"{rid}: {status} needs at least one code file and one test")
        if status != "done" and not str(entry.get("note", "")).strip():
            problems.append(f"{rid}: {status} needs a note saying exactly what is missing")
        for f in files:
            if not (root / f).exists():
                problems.append(f"{rid}: file {f} does not exist")
        for t in tests:
            path_part, _, name = str(t).partition("::")
            target = root / path_part
            if not target.exists():
                problems.append(f"{rid}: test file {path_part} does not exist")
            elif name and not _test_defined(target, name):
                problems.append(f"{rid}: {name} is not defined in {path_part}")
    return problems


def render(entries: dict[str, dict], requirements: list[Requirement]) -> str:  # type: ignore[type-arg]
    counts = {s: sum(1 for r in requirements if entries[r.id]["status"] == s) for s in STATUSES}
    lines = [
        "# Requirements traceability",
        "",
        "Generated from `docs/traceability.yml` by `scripts/traceability.py` (do not edit by hand). Source of truth for the requirements: `../PRD.md`.",
        "",
        f"**{len(requirements)} requirements:** "
        + ", ".join(f"{counts[s]} {s}" for s in STATUSES)
        + ".",
        "",
        "* **done** - built and proven by automated, offline tests.",
        "* **partial** - built and tested, with the stated limit (usually: never run against the real external service).",
        "* **human** - the remaining work is for people (counsel, testers, operators).",
        "* **deferred** - consciously not built yet.",
        "",
        "| Requirement | Pri | Status | How it is met | Code | Proof | What is missing |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in requirements:
        e = entries[r.id]
        code = "<br>".join(f"`{f}`" for f in e.get("files") or [])
        proof = "<br>".join(f"`{t}`" for t in e.get("tests") or [])
        short = r.text if len(r.text) <= 90 else r.text[:87] + "..."
        lines.append(
            f"| **{r.id}** {short} | {r.priority} | {e['status']} | {str(e.get('summary', '')).strip()} | {code} | {proof} | {str(e.get('note', '')).strip()} |".replace(
                "\n", " "
            )
        )
    lines += [
        "",
        "## What only people can finish (PRD section 11 gate for Phase 3)",
        "",
        "| Item | Status in this repository |",
        "|---|---|",
        "| Legal opinion in each launch jurisdiction | **human** - drafts of terms, risk disclosure and privacy notice are in `docs/legal/` for counsel; the region switches default to *off* until a clearance is recorded |",
        "| Broker/exchange API terms reviewed; registrations or whitelists done | **human** - tracked per venue by the region policy (`IN` live execution stays off until cleared) |",
        "| Terms, risk disclosure, privacy versioned and accepted | **done in code** - versions, acceptance records and the live gate; the *text* needs counsel |",
        "| No withdrawal-capable keys accepted | **done** - verified at link time (`backend/tests/test_broker_linking.py`) |",
        "| Penetration test and fixes; secrets scanning in CI | secrets scanning **done** (`scripts/scan_secrets.py`); penetration test **human** - scope in `docs/security/pentest-scope.md` |",
        "| Paper-to-live promotion rules enforced in code | **done** (`backend/tests/test_backtest_promotion.py`, `backend/tests/safety/`) |",
        "| Kill switch and reconciler drills documented | **done** - `docs/runbook-dr.md`, `docs/safety-matrix.md`; a live-venue drill needs real accounts |",
        "| Incident response and user communication plan | **human** - `docs/security/incident-response.md` is the engineering half; communication wording needs the operator |",
        '| Marketing review: no return claims, "not investment advice" | **done** - `scripts/lint_claims.py` in the release gate; a human review of final copy is still advised |',
        "",
        "## Open questions (PRD section 12) and the defaults this build assumes",
        "",
        "| # | Question | Default assumed | Where it shows |",
        "|---|---|---|---|",
        "| 1 | Recommendations to users, or only each user's own strategy? | **Only the user's own configured strategy**: nothing is recommended, the UI says so, and the AI output is an explanation of a trade the user's strategy proposed | disclaimer in the shell, `docs/legal/` |",
        "| 2 | MT5 in SaaS: worker pool, bridge or self-host? | **Self-hosted worker** for now; the per-tenant isolated-worker seam exists | `docs/mt5-saas-design.md`, `app/rules/isolation.py` |",
        "| 3 | Which Indian segments in v1? | **Cash equity and index futures** (lot size, margin and circuit checks are in the risk engine); options are not built | `docs/risk-rules.md` |",
        "| 4 | Skills marketplace, and liability for third-party skills? | **Out of scope for v1**: skills are the user's own content, scanned on load | FR-M4-08 |",
        "| 5 | Pricing model? | **Not decided**: plans are data (`config/plans.yaml`), metering is derived from stored usage, Stripe and Razorpay seams exist | `app/platform/quotas.py` |",
        "| 6 | TradingView webhook (Premium) acceptable, or chart polling? | **Webhook first**; chart polling exists as an optional source | `docs/webhooks.md` |",
        "| 7 | Data licensing for redistributing market data in SaaS? | **Not redistributed**: the platform shows data to its own user only; needs counsel before any multi-user data display | PRD section 12 |",
        "| 8 | LLM data-processing terms for journals sent to a third party? | **Minimised**: secrets and account numbers are redacted before sending; the privacy notice names the provider as a processor; terms need counsel | `app/llm/redact.py`, `docs/legal/privacy.md` |",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    requirements = prd_requirements()
    entries = yaml.safe_load(SOURCE.read_text(encoding="utf-8")) or {}
    problems = validate(entries, requirements)
    for p in problems:
        print("traceability:", p)
    if problems:
        print(f"traceability: {len(problems)} problem(s)")
        return 1
    text = render(entries, requirements)
    if "--write" in argv:
        TARGET.write_text(text, encoding="utf-8", newline="\n")
        print(f"wrote {TARGET.relative_to(ROOT)}")
    if "--check" in argv and (not TARGET.exists() or TARGET.read_text(encoding="utf-8") != text):
        print(
            "traceability: docs/TRACEABILITY.md is out of date; run scripts/traceability.py --write"
        )
        return 1
    done = sum(1 for e in entries.values() if e["status"] == "done")
    print(f"traceability: {len(requirements)} requirements, {done} done, all entries valid")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
