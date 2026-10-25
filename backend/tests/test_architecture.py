"""Principle 5/7 as executable rules: core is SDK-free, the risk engine is pure (import-linter)."""

from __future__ import annotations

import re
import sys
import textwrap
from pathlib import Path

import pytest
from importlinter.cli import lint_imports

from app.core.config import Settings

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def at_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(ROOT)
    monkeypatch.syspath_prepend(str(ROOT / "backend"))


def test_project_import_contracts_hold(at_root: None) -> None:
    assert lint_imports(config_filename=str(ROOT / "pyproject.toml")) == 0


def test_contract_mechanism_detects_a_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Negative control: a core module importing an SDK must break the contract."""
    pkg = tmp_path / "negpkg" / "core"
    pkg.mkdir(parents=True)
    (tmp_path / "negpkg" / "__init__.py").write_text("")
    (pkg / "__init__.py").write_text("")
    (pkg / "bad.py").write_text("import sqlalchemy\n")
    cfg = tmp_path / ".importlinter"
    cfg.write_text(
        textwrap.dedent(
            """
            [importlinter]
            root_package = negpkg
            include_external_packages = True

            [importlinter:contract:1]
            name = core is SDK-free
            type = forbidden
            source_modules = negpkg.core
            forbidden_modules = sqlalchemy
            """
        )
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    for mod in [m for m in sys.modules if m.startswith("negpkg")]:
        del sys.modules[mod]
    assert lint_imports(config_filename=str(cfg)) == 1


def test_core_has_no_wall_clock_or_uuid4_calls() -> None:
    """Domain code must take time/ids from the injectable Clock/IdGenerator (replay-safe)."""
    allowed = {"clock.py", "logging.py"}  # the injectable implementations + log ids
    offenders = []
    for path in (ROOT / "backend" / "app" / "core").rglob("*.py"):
        if path.name in allowed:
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"datetime\.now\(|datetime\.utcnow\(|uuid\.uuid4\(|time\.time\(", text):
            offenders.append(path.name)
    assert not offenders, f"use Clock/IdGenerator instead in: {offenders}"


def test_env_example_matches_settings() -> None:
    declared = set(
        re.findall(r"^#?\s*(HNYZON_[A-Z_]+)=", (ROOT / ".env.example").read_text(), re.M)
    )
    known = {f"HNYZON_{n.upper()}" for n in Settings.model_fields}
    assert declared <= known, f"unknown settings in .env.example: {declared - known}"
