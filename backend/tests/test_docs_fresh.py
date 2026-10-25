"""Docs generated from code must match the committed files (prevents documentation drift)."""

from __future__ import annotations

from pathlib import Path

from app.core.docsgen import config_reference, schema_json, schema_models

DOCS = Path(__file__).resolve().parents[2] / "docs"
HINT = "run `uv run python scripts/dev.py docs` and commit the result"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8").replace("\r\n", "\n")


def test_config_reference_is_fresh() -> None:
    assert _read(DOCS / "config-reference.md") == config_reference(), HINT


def test_risk_rules_doc_is_fresh() -> None:
    from app.risk.docs import render_risk_rules

    assert _read(DOCS / "risk-rules.md") == render_risk_rules(), HINT


def test_json_schemas_are_fresh_and_complete() -> None:
    models = schema_models()
    assert {"OrderIntent", "RiskDecision", "Verdict", "TriggerEvent", "MarketSnapshot"} <= set(
        models
    )
    for name, model in models.items():
        assert _read(DOCS / "schemas" / f"{name}.json") == schema_json(model), f"{name}: {HINT}"
    on_disk = {p.stem for p in (DOCS / "schemas").glob("*.json")}
    assert on_disk == set(models), f"stale schema files: {on_disk ^ set(models)}"


def test_every_setting_has_a_description() -> None:
    from app.core.config import Settings

    missing = [n for n, f in Settings.model_fields.items() if not f.description]
    assert not missing, f"document these settings: {missing}"
