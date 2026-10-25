"""Dependency vulnerability audit (PRD section 6 "dependency scanning").

    uv run python scripts/audit_deps.py [--strict] [--json out.json]

Runs ``pip-audit`` against the locked Python dependencies and ``npm audit`` against the frontend, whichever tools exist on this machine, and
summarises findings by severity. A tool that is missing or cannot reach its advisory database is reported as SKIPPED with the reason - never as
"clean". Exit status: 1 when a high or critical advisory is found; with ``--strict`` also 1 when an audit could not run (the release gate uses
``--strict`` in CI, where the network is available).
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
BLOCKING = {"high", "critical"}


@dataclass
class Result:
    tool: str
    status: str  # clean | findings | skipped
    detail: str = ""
    advisories: list[dict[str, str]] = field(default_factory=list)

    @property
    def blocking(self) -> list[dict[str, str]]:
        return [
            a
            for a in self.advisories
            if a.get("severity", "unknown") in BLOCKING or a.get("severity") == "unknown"
        ]


def _run(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=300, check=False)


def audit_python() -> Result:
    exe = shutil.which("pip-audit")
    if exe is None:
        return Result(
            "pip-audit", "skipped", "pip-audit is not installed (uv tool install pip-audit)"
        )
    with tempfile.TemporaryDirectory() as tmp:
        requirements = Path(tmp) / "requirements.txt"
        export = _run(
            [
                "uv",
                "export",
                "--no-hashes",
                "--no-dev",
                "--no-emit-project",
                "-o",
                str(requirements),
            ],
            ROOT,
        )
        if export.returncode != 0:
            return Result(
                "pip-audit",
                "skipped",
                f"could not export the lock file: {export.stderr.strip()[:200]}",
            )
        done = _run(
            [exe, "-r", str(requirements), "--format", "json", "--progress-spinner", "off"], ROOT
        )
    try:
        data = json.loads(done.stdout)
    except ValueError:
        return Result(
            "pip-audit",
            "skipped",
            f"no readable output (exit {done.returncode}): {(done.stderr or done.stdout).strip()[:200]}",
        )
    advisories = [
        {
            "package": dep["name"],
            "version": dep["version"],
            "id": vuln["id"],
            "severity": "unknown",
            "fix": ", ".join(vuln.get("fix_versions", [])) or "none",
        }
        for dep in data.get("dependencies", [])
        for vuln in dep.get("vulns", [])
    ]
    return Result(
        "pip-audit",
        "findings" if advisories else "clean",
        f"{len(data.get('dependencies', []))} packages checked",
        advisories,
    )


def audit_node() -> Result:
    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if npm is None or not (FRONTEND / "package-lock.json").exists():
        return Result("npm audit", "skipped", "npm or package-lock.json is missing")
    done = _run([npm, "audit", "--omit=dev", "--json"], FRONTEND)
    try:
        data = json.loads(done.stdout)
    except ValueError:
        return Result(
            "npm audit",
            "skipped",
            f"no readable output (exit {done.returncode}): {(done.stderr or done.stdout).strip()[:200]}",
        )
    if "error" in data:
        return Result(
            "npm audit", "skipped", str(data["error"].get("summary", data["error"]))[:200]
        )
    advisories = [
        {
            "package": name,
            "version": str(v.get("range", "")),
            "id": ",".join(
                str(x.get("source", "")) for x in v.get("via", []) if isinstance(x, dict)
            )
            or "indirect",
            "severity": str(v.get("severity", "unknown")),
            "fix": "available" if v.get("fixAvailable") else "none",
        }
        for name, v in (data.get("vulnerabilities") or {}).items()
    ]
    meta = data.get("metadata", {}).get("dependencies", {})
    return Result(
        "npm audit",
        "findings" if advisories else "clean",
        f"{meta.get('prod', '?')} production packages checked",
        advisories,
    )


def audit_container() -> Result:
    """Misconfiguration and vulnerability scan of the Dockerfile / compose files with Trivy, when it is installed."""
    trivy = shutil.which("trivy")
    if trivy is None:
        return Result(
            "trivy (container / IaC)",
            "skipped",
            "trivy is not installed (https://trivy.dev); the Dockerfile and compose files are not scanned",
        )
    done = _run(
        [trivy, "config", "--format", "json", "--severity", "HIGH,CRITICAL", "--quiet", "."], ROOT
    )
    try:
        data = json.loads(done.stdout or "{}")
    except ValueError:
        return Result(
            "trivy (container / IaC)",
            "skipped",
            f"no readable output (exit {done.returncode}): {(done.stderr or done.stdout).strip()[:200]}",
        )
    advisories = [
        {
            "package": res.get("Target", ""),
            "version": "",
            "id": m.get("ID", ""),
            "severity": str(m.get("Severity", "unknown")).lower(),
            "fix": str(m.get("Resolution", ""))[:80] or "see rule",
        }
        for res in data.get("Results", [])
        for m in res.get("Misconfigurations") or []
    ]
    return Result(
        "trivy (container / IaC)",
        "findings" if advisories else "clean",
        "Dockerfile and compose files",
        advisories,
    )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--strict", action="store_true")
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args(argv)
    results = [audit_python(), audit_node(), audit_container()]
    exit_code = 0
    for r in results:
        print(f"{r.tool}: {r.status.upper()} - {r.detail}")
        for a in r.advisories:
            print(
                f"    {a['severity']:8} {a['package']} {a['version']} {a['id']} (fix: {a['fix']})"
            )
        if r.blocking:
            exit_code = 1
        if r.status == "skipped" and args.strict:
            exit_code = 1
    if args.json:
        args.json.write_text(json.dumps([asdict(r) for r in results], indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
