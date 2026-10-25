"""Cross-platform task runner (replaces `make`, which is absent on Windows).

Usage: uv run python scripts/dev.py <target>
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"


def run(*cmd: str, cwd: Path = ROOT, env: dict[str, str] | None = None) -> None:
    print("+", " ".join(cmd), flush=True)
    merged = {**os.environ, **(env or {})}
    if "UV_PROJECT_ENVIRONMENT" not in merged and "OneDrive" in str(ROOT):
        # keep the venv out of OneDrive sync
        merged["UV_PROJECT_ENVIRONMENT"] = str(Path.home() / ".venvs" / "hnyzon")
    result = subprocess.run(cmd, cwd=cwd, env=merged, check=False)
    if result.returncode != 0:
        sys.exit(result.returncode)


def install() -> None:
    run("uv", "sync")


def lint() -> None:
    run("uv", "run", "ruff", "check", "backend", "scripts")
    run("uv", "run", "ruff", "format", "--check", "backend", "scripts")


def typecheck() -> None:
    run("uv", "run", "mypy", "backend/app")


def imports() -> None:
    run("uv", "run", "lint-imports", cwd=ROOT, env={"PYTHONPATH": str(BACKEND)})


COVERAGE_MIN_COMBINED = "95"  # SQLite + Postgres suites together
COVERAGE_MIN_SQLITE_ONLY = "90"  # Postgres-only branches (ddl.py, RLS paths) are not exercised


def test() -> None:
    """One coverage run. With TEST_DATABASE_URL set it includes the Postgres/RLS tests."""
    combined = bool(os.environ.get("TEST_DATABASE_URL"))
    run(
        "uv",
        "run",
        "pytest",
        *([] if combined else ["-m", "not postgres"]),
        "--cov",
        "--cov-report=term-missing:skip-covered",
        f"--cov-fail-under={COVERAGE_MIN_COMBINED if combined else COVERAGE_MIN_SQLITE_ONLY}",
    )
    if not combined:
        print("NOTE: Postgres tests skipped locally (no TEST_DATABASE_URL). Required in CI.")
    if not os.environ.get("TEST_REDIS_URL"):
        print("NOTE: Redis conformance tests skipped locally (no TEST_REDIS_URL). Required in CI.")


def test_pg() -> None:
    if not os.environ.get("TEST_DATABASE_URL"):
        print("TEST_DATABASE_URL not set; Postgres tests cannot run (mandatory in CI).")
        sys.exit(2)
    run("uv", "run", "pytest", "-m", "postgres")


def risk_cov() -> None:
    """Module 3 DoD: 100% BRANCH coverage of the pure risk engine from its own tests."""
    run("uv", "run", "pytest", "backend/tests", "-k", "test_risk", "-q", "-p", "no:logging",
        "--cov=app.risk", "--cov-branch", "--cov-fail-under=100", "--cov-report=term-missing:skip-covered")  # fmt: skip


def exec_cov() -> None:
    """Module 4 DoD: 100% BRANCH coverage of the executor package (the last gate before real money)."""
    run("uv", "run", "pytest", "backend/tests", "-k", "test_execution", "-q", "-p", "no:logging",
        "--cov=app.execution", "--cov-branch", "--cov-fail-under=100", "--cov-report=term-missing:skip-covered")  # fmt: skip


def evals() -> None:
    """Module 5 DoD: the golden agent scenarios pass (scripted model) and the prompt baseline is in sync."""
    run("uv", "run", "python", "-m", "app.agents.evals", env={"PYTHONPATH": str(BACKEND)})


def _npm() -> str:
    import shutil

    found = shutil.which("npm")
    if found is None:
        print("npm was not found on PATH (install Node 20+ to build or test the dashboard)")
        sys.exit(2)
    return found


def web_install() -> None:
    run(_npm(), "install", "--legacy-peer-deps", cwd=FRONTEND)


def web_gen() -> None:
    """Regenerate frontend/openapi.json and the TypeScript request/route types from the API."""
    run("uv", "run", "python", "scripts/gen_openapi.py")
    run("uv", "run", "python", "scripts/gen_ts_client.py")
    run("uv", "run", "python", "scripts/gen_dashboard.py")


def web_check() -> None:
    """CI: the committed OpenAPI document, TS types and Grafana dashboard match what the code generates."""
    run("uv", "run", "python", "scripts/gen_openapi.py", "--check")
    run("uv", "run", "python", "scripts/gen_ts_client.py", "--check")


def web_test() -> None:
    run(_npm(), "run", "typecheck", cwd=FRONTEND)
    run(_npm(), "test", cwd=FRONTEND)


def web_build() -> None:
    run(_npm(), "run", "build", cwd=FRONTEND)


def e2e() -> None:
    """Module 7 DoD: Playwright (+ axe) against the real backend started by scripts/e2e_server.py."""
    web_build()
    env = {"E2E_PYTHON": "uv run python"}
    run(_npm(), "exec", "--", "playwright", "test", cwd=FRONTEND, env=env)


def mutation() -> None:
    run("uv", "run", "python", "scripts/mutation_check.py")


def docs() -> None:
    run("uv", "run", "python", "scripts/gen_docs.py")


def migrate() -> None:
    run("uv", "run", "alembic", "-c", "backend/alembic.ini", "upgrade", "head")


def up() -> None:
    run("docker", "compose", "-f", "deploy/docker-compose.yml", "up", "-d", "--build", "--wait")


def down() -> None:
    run("docker", "compose", "-f", "deploy/docker-compose.yml", "down")


def safety() -> None:
    """Module 8 DoD: the end-to-end safety scenarios (docs/safety-matrix.md)."""
    run("uv", "run", "pytest", "backend/tests/safety", "-q", "-p", "no:cacheprovider", "--no-cov")


def scan_secrets() -> None:
    """PRD section 11: secrets scanning in CI."""
    run("uv", "run", "python", "scripts/scan_secrets.py")


def claims() -> None:
    """PRD section 11: no return claims, 'not investment advice' present."""
    run("uv", "run", "python", "scripts/lint_claims.py")


def traceability() -> None:
    """Every PRD requirement has a status, code and proof; docs/TRACEABILITY.md is current."""
    run("uv", "run", "python", "scripts/traceability.py", "--check")


def audit() -> None:
    """Dependency advisories (pip-audit and npm audit). Strict in CI, where the network is available."""
    run(
        "uv",
        "run",
        "python",
        "scripts/audit_deps.py",
        *(["--strict"] if os.environ.get("CI") else []),
    )


def loadtest() -> None:
    """PRD section 6 latency budgets on the real composition root (~3 minutes at realistic model latency)."""
    run("uv", "run", "python", "scripts/loadtest.py")


def ci() -> None:
    lint()
    typecheck()
    imports()
    test()
    risk_cov()
    exec_cov()
    evals()
    web_check()
    web_test()
    scan_secrets()
    claims()
    traceability()


def release_gate() -> None:
    """Everything that must be green before a release, with a pass/fail table. Does not stop at the first failure.

    ``RELEASE_GATE_SKIP=e2e,loadtest`` leaves named steps out (they are shown as SKIP, never as PASS).
    """
    import time

    skip = {x.strip() for x in os.environ.get("RELEASE_GATE_SKIP", "").split(",") if x.strip()}
    merged = {**os.environ}
    if "UV_PROJECT_ENVIRONMENT" not in merged and "OneDrive" in str(ROOT):
        merged["UV_PROJECT_ENVIRONMENT"] = str(Path.home() / ".venvs" / "hnyzon")
    combined = bool(os.environ.get("TEST_DATABASE_URL"))
    unit_cmd = ["uv", "run", "pytest", *([] if combined else ["-m", "not postgres"]), "--cov", "--cov-report=term:skip-covered", "-q",
                f"--cov-fail-under={COVERAGE_MIN_COMBINED if combined else COVERAGE_MIN_SQLITE_ONLY}"]  # fmt: skip
    steps: list[tuple[str, list[str], Path, dict[str, str]]] = [
        ("lint", ["uv", "run", "ruff", "check", "backend", "scripts"], ROOT, {}),
        ("format", ["uv", "run", "ruff", "format", "--check", "backend", "scripts"], ROOT, {}),
        ("types", ["uv", "run", "mypy", "backend/app"], ROOT, {}),
        ("import contracts", ["uv", "run", "lint-imports"], ROOT, {"PYTHONPATH": str(BACKEND)}),
        ("unit + integration" + (" (sqlite + postgres)" if combined else " (sqlite only)"), unit_cmd, ROOT, {}),
        ("safety scenarios", ["uv", "run", "pytest", "backend/tests/safety", "-q", "--no-cov"], ROOT, {}),
        ("risk engine 100% branches", ["uv", "run", "pytest", "backend/tests", "-k", "test_risk", "-q", "-p", "no:logging", "--cov=app.risk", "--cov-branch", "--cov-fail-under=100"], ROOT, {}),
        ("executor 100% branches", ["uv", "run", "pytest", "backend/tests", "-k", "test_execution", "-q", "-p", "no:logging", "--cov=app.execution", "--cov-branch", "--cov-fail-under=100"], ROOT, {}),
        ("agent evals", ["uv", "run", "python", "-m", "app.agents.evals"], ROOT, {"PYTHONPATH": str(BACKEND)}),
        ("frontend types + generated client", ["uv", "run", "python", "scripts/dev.py", "web-check"], ROOT, {}),
        ("frontend unit tests", ["uv", "run", "python", "scripts/dev.py", "web-test"], ROOT, {}),
        ("browser e2e + accessibility", ["uv", "run", "python", "scripts/dev.py", "e2e"], ROOT, {}),
        ("secrets scan", ["uv", "run", "python", "scripts/scan_secrets.py"], ROOT, {}),
        ("marketing claims lint", ["uv", "run", "python", "scripts/lint_claims.py"], ROOT, {}),
        ("requirements traceability", ["uv", "run", "python", "scripts/traceability.py", "--check"], ROOT, {}),
        ("dependency audit", ["uv", "run", "python", "scripts/audit_deps.py", *(["--strict"] if os.environ.get("CI") else [])], ROOT, {}),
        ("performance budgets", ["uv", "run", "python", "scripts/loadtest.py"], ROOT, {}),
    ]  # fmt: skip
    keys = {"lint": "lint", "format": "format", "types": "types", "safety scenarios": "safety", "browser e2e + accessibility": "e2e",
            "performance budgets": "loadtest", "dependency audit": "audit", "unit + integration": "unit"}  # fmt: skip
    results: list[tuple[str, str, float]] = []
    for name, cmd, cwd, env in steps:
        key = next((k for label, k in keys.items() if name.startswith(label)), name)
        if key in skip or name in skip:
            results.append((name, "SKIP", 0.0))
            continue
        print(f"\n=== {name}: {' '.join(cmd)}", flush=True)
        started = time.perf_counter()
        done = subprocess.run(cmd, cwd=cwd, env={**merged, **env}, check=False)
        results.append(
            (name, "PASS" if done.returncode == 0 else "FAIL", time.perf_counter() - started)
        )
    width = max(len(n) for n, _, _ in results)
    print("\n" + "=" * (width + 22))
    print("RELEASE GATE")
    for name, status, took in results:
        print(f"  {status:5} {name:{width}} {took:7.1f}s")
    failed = [n for n, st, _ in results if st == "FAIL"]
    skipped = [n for n, st, _ in results if st == "SKIP"]
    verdict = (
        "RED: " + ", ".join(failed)
        if failed
        else ("GREEN (with skipped steps: " + ", ".join(skipped) + ")" if skipped else "GREEN")
    )
    print("=" * (width + 22) + f"\n  {verdict}")
    if not combined:
        print("  note: Postgres tests did not run (no TEST_DATABASE_URL); a release needs them.")
    sys.exit(1 if failed else 0)


TARGETS = {
    "install": install,
    "lint": lint,
    "typecheck": typecheck,
    "imports": imports,
    "test": test,
    "test-pg": test_pg,
    "risk-cov": risk_cov,
    "exec-cov": exec_cov,
    "evals": evals,
    "web-install": web_install,
    "web-gen": web_gen,
    "web-check": web_check,
    "web-test": web_test,
    "web-build": web_build,
    "e2e": e2e,
    "mutation": mutation,
    "docs": docs,
    "migrate": migrate,
    "up": up,
    "down": down,
    "safety": safety,
    "scan-secrets": scan_secrets,
    "claims": claims,
    "traceability": traceability,
    "audit": audit,
    "loadtest": loadtest,
    "ci": ci,
    "release-gate": release_gate,
}

if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in TARGETS:
        print("targets:", ", ".join(TARGETS))
        sys.exit(1)
    TARGETS[sys.argv[1]]()
