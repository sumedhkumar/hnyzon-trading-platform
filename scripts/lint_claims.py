"""Marketing-claims linter (PRD section 10 "no performance claims", section 11 "Marketing review: no return claims, 'not investment advice'").

Scans user-facing text (README, the docs a customer reads, the dashboard's strings, the legal drafts) for wording that promises or implies
returns, and checks that the required disclaimer is present where a customer first looks. A line may use a banned phrase when it is
clearly saying the product does NOT do that ("never guaranteed", "no promise of profit"), or carries ``claims-ok``.

    uv run python scripts/lint_claims.py [--root PATH]
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

BANNED = [
    r"guarantee[ds]?\b",
    r"risk[- ]free",
    r"no[- ]risk",
    r"can'?t lose",
    r"cannot lose",
    r"never lose",
    r"sure[- ]?fire",
    r"double your",
    r"get rich",
    r"passive income",
    r"financial freedom",
    r"beat the market",
    r"outperform(?:s|ing)? the market",
    r"\b\d{2,3}\s?% (?:win rate|accuracy|returns?|annual|profit)",
    r"consistent(?:ly)? profit",
    r"profits? (?:every|each) (?:day|week|month)",
    r"make money (?:while|on autopilot)",
    r"AI that (?:wins|never)",
]
BANNED_RE = re.compile("|".join(f"(?:{p})" for p in BANNED), re.IGNORECASE)
NEGATION_RE = re.compile(
    r"\b(?:no|not|never|nor|cannot|can't|without|does not|do not|doesn't|don't|isn't|aren't|rather than|instead of|avoid|refus\w+|"
    r"forbid\w*|reject\w*|ban\w*|lint\w*|claim\w*|promis\w*)\b",
    re.IGNORECASE,
)
SCAN_SUFFIXES = {".md", ".tsx", ".ts", ".html", ".txt", ".yml", ".yaml"}
SCAN_ROOTS = ["README.md", "docs", "frontend/src", "frontend/index.html", "deploy"]
SKIP_PARTS = {
    "node_modules",
    "dist",
    "schemas",
    "adr",
    "screens",
    "api-reference.md",
    "HANDOFF.md",
    "traceability.yml",
}
SKIP_SUFFIXES = (".test.tsx", ".test.ts", "schema.ts")

REQUIRED = {  # file -> phrase that must be present (case-insensitive)
    "README.md": "not investment advice",
    "frontend/src/shell/Shell.tsx": "not investment advice",
    "docs/legal/risk-disclosure.md": "not investment advice",
}


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    text: str
    problem: str


def _files(root: Path) -> list[Path]:
    out: list[Path] = []
    for entry in SCAN_ROOTS:
        base = root / entry
        if base.is_file():
            out.append(base)
        elif base.is_dir():
            out.extend(
                p for p in sorted(base.rglob("*")) if p.is_file() and p.suffix in SCAN_SUFFIXES
            )
    return [
        p
        for p in out
        if not (SKIP_PARTS & set(p.relative_to(root).parts)) and not p.name.endswith(SKIP_SUFFIXES)
    ]


def lint_text(text: str, path: str = "<text>") -> list[Finding]:
    findings = []
    for number, line in enumerate(text.splitlines(), 1):
        if "claims-ok" in line:
            continue
        match = BANNED_RE.search(line)
        if match and not NEGATION_RE.search(line):
            findings.append(
                Finding(path, number, line.strip()[:120], f"claim-like wording: '{match.group(0)}'")
            )
    return findings


def lint(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    for path in _files(root):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        findings.extend(lint_text(text, str(path.relative_to(root)).replace("\\", "/")))
    for rel, phrase in REQUIRED.items():
        target = root / rel
        if not target.is_file():
            findings.append(
                Finding(rel, 0, "", f"required file is missing (must contain '{phrase}')")
            )
        elif phrase.lower() not in target.read_text(encoding="utf-8").lower():
            findings.append(Finding(rel, 0, "", f"required disclaimer missing: '{phrase}'"))
    return findings


def main(argv: list[str]) -> int:
    root = Path(argv[argv.index("--root") + 1]).resolve() if "--root" in argv else ROOT
    findings = lint(root)
    for f in findings:
        print(f"{f.path}:{f.line}: {f.problem}  | {f.text}")
    print(f"claims lint: {len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
