"""PRD section 11 gates as code: secrets scanning in CI, the marketing-claims linter, and the repository passing both."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from app.platform.secret_scan import find_values, scan_text, scan_tree

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str):  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# ---- secret scanning --------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("kind", "line"),
    [
        ("anthropic-key", "KEY = 'sk-ant-api03-" + "A" * 30 + "'"),
        ("aws-access-key", "id = AKIA" + "B" * 16),
        # secret-scan: allow-next
        ("private-key", "-----BEGIN RSA PRIVATE KEY-----"),
        ("github-token", "t = ghp_" + "c" * 36),
        ("telegram-bot-token", "bot 1234567890:" + "d" * 35),
        ("jwt", "eyJ" + "a" * 12 + ".eyJ" + "b" * 12 + "." + "c" * 12),
        ("assigned-secret", 'password = "' + "Zq9" * 8 + '"'),
        ("stripe-live-key", "sk_live_" + "e" * 20),
    ],
)
def test_the_scanner_finds_each_kind_of_credential_and_never_prints_the_whole_value(
    kind: str, line: str
) -> None:
    (finding,) = scan_text(line)
    assert finding.kind == kind and finding.line == 1
    assert len(finding.excerpt) < len(line)  # masked


def test_placeholders_and_marked_lines_are_not_findings() -> None:
    assert scan_text('password = "change-me-to-something-long"') == []
    assert scan_text("# secret-scan: allow-next\nKEY = 'AKIA" + "B" * 16 + "'") == []
    assert scan_text("KEY = 'AKIA" + "B" * 16 + "'  # secret-scan: allow") == []
    assert scan_text("nothing to see here") == []


def test_known_values_are_found_anywhere_and_reported_masked() -> None:
    leaked = find_values(
        "log line with hunter2-very-secret inside", ["hunter2-very-secret", "absent-value", ""]
    )
    assert len(leaked) == 1 and "hunter2-very-secret" not in leaked[0]
    assert find_values(b"bytes with hunter2-very-secret", ["hunter2-very-secret"])


def test_the_repository_itself_is_clean() -> None:
    # the local .env holds the operator's real keys; it is gitignored and dockerignored, so it never ships
    assert [f for f in scan_tree(ROOT) if f.path != ".env"] == []


def test_scan_tree_skips_binaries_and_build_output(tmp_path: Path) -> None:
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "x.js").write_text("k = 'AKIA" + "B" * 16 + "'")
    (tmp_path / "image.png").write_bytes(b"AKIA" + b"B" * 16)
    (tmp_path / "bad.py").write_text("k = 'AKIA" + "B" * 16 + "'")
    found = scan_tree(tmp_path)
    assert [f.path for f in found] == ["bad.py"]


# ---- marketing claims -----------------------------------------------------------------------------------------------------------------------
def test_claim_like_wording_is_flagged_unless_the_line_denies_it() -> None:
    claims = _load("lint_claims")
    assert claims.lint_text("Guaranteed profits every month!")
    assert claims.lint_text("Our AI beats the market with 90% win rate")
    assert claims.lint_text("A risk-free way to get rich")
    assert claims.lint_text("Passive income while you sleep")
    assert claims.lint_text("We never guarantee profit") == []  # a denial is not a claim
    assert claims.lint_text("Returns are not guaranteed.") == []
    assert claims.lint_text("fully guaranteed  <!-- claims-ok -->") == []
    assert claims.lint_text("Automation for your own strategies.") == []


def test_the_repository_makes_no_return_claims_and_says_it_is_not_investment_advice() -> None:
    claims = _load("lint_claims")
    assert claims.lint(ROOT) == []


def test_a_missing_disclaimer_is_a_finding(tmp_path: Path) -> None:
    claims = _load("lint_claims")
    (tmp_path / "README.md").write_text("Hello")
    problems = [f.problem for f in claims.lint(tmp_path)]
    assert any("required disclaimer missing" in p for p in problems)
    assert any("required file is missing" in p for p in problems)


async def test_the_load_test_harness_runs_end_to_end_and_reports_against_the_budgets(
    tmp_path: Path,
) -> None:
    """A miniature run of scripts/loadtest.py: the harness itself must keep working, or the performance evidence rots."""
    loadtest = _load("loadtest")
    report = await loadtest.run(
        webhooks=6, rules_only=3, ai=5, rate_per_minute=50, seconds=6, scale=0.02, tmp=tmp_path
    )
    assert report.ok, loadtest.render(report)
    assert [s.name for s in report.stats][:3] == [
        "webhook ack",
        "rules_only verdict",
        "ai_filter trigger -> verdict",
    ]
    assert "p95" in loadtest.render(report) and report.assumptions["transport"].startswith(
        "in-process"
    )


# ---- the evidence documents are checked against the code ---------------------------------------------------------------------------------
def test_the_safety_matrix_names_only_tests_that_exist() -> None:
    import re

    text = (ROOT / "docs" / "safety-matrix.md").read_text(encoding="utf-8")
    ids = re.findall(r"`(backend/tests/[\w/]+\.py(?:::\w+)?)`", text)
    assert len(ids) >= 40, "the matrix lost its references"
    missing: list[str] = []
    for ref in ids:
        path, _, name = ref.partition("::")
        target = ROOT / path
        if not target.exists() or (
            name
            and not re.search(
                rf"^\s*(async\s+)?def {name}\b", target.read_text(encoding="utf-8"), re.MULTILINE
            )
        ):
            missing.append(ref)
    assert missing == []


def test_every_safety_scenario_is_in_the_matrix() -> None:
    import re

    matrix = (ROOT / "docs" / "safety-matrix.md").read_text(encoding="utf-8")
    scenarios = set()
    for path in (ROOT / "backend" / "tests" / "safety").glob("test_*.py"):
        scenarios |= set(
            re.findall(
                r"^(?:async )?def (test_s\d\w+)\(", path.read_text(encoding="utf-8"), re.MULTILINE
            )
        )
    assert len(scenarios) >= 28
    assert [s for s in sorted(scenarios) if s not in matrix] == []


def test_the_requirements_traceability_is_complete_valid_and_current() -> None:
    trace = _load("traceability")
    requirements = trace.prd_requirements()
    assert len(requirements) == 126
    import yaml

    entries = yaml.safe_load((ROOT / "docs" / "traceability.yml").read_text(encoding="utf-8"))
    assert trace.validate(entries, requirements) == []
    assert (ROOT / "docs" / "TRACEABILITY.md").read_text(encoding="utf-8") == trace.render(
        entries, requirements
    )


def test_the_traceability_validator_rejects_gaps(tmp_path: Path) -> None:
    trace = _load("traceability")
    requirements = trace.prd_requirements()[:3]
    ok = {
        "status": "done",
        "summary": "x",
        "files": ["README.md"],
        "tests": ["backend/tests/test_release_checks.py"],
    }
    entries = {
        requirements[0].id: ok,
        requirements[1].id: {**ok, "status": "partial"},
        "FR-M9-99": ok,
    }
    problems = trace.validate(entries, requirements)
    assert any("FR-M1-03: no entry" in p for p in problems)
    assert any("partial needs a note" in p or "needs a note" in p for p in problems)
    assert any("FR-M9-99" in p and "does not define" in p for p in problems)
    bad = {
        requirements[0].id: {
            **ok,
            "files": ["nope.py"],
            "tests": ["backend/tests/test_release_checks.py::test_not_there"],
        }
    }
    problems = trace.validate(bad, requirements[:1])
    assert any("nope.py does not exist" in p for p in problems) and any(
        "test_not_there is not defined" in p for p in problems
    )
    assert trace.validate({requirements[0].id: {"status": "maybe"}}, requirements[:1])
