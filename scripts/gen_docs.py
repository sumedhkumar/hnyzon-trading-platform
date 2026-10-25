"""Regenerate docs/config-reference.md and docs/schemas/*.json from code."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.core.docsgen import config_reference, schema_json, schema_models  # noqa: E402
from app.risk.docs import render_risk_rules  # noqa: E402


def api_reference() -> str:
    """A human-readable list of every route with the first line of its docstring (the OpenAPI document has the full schema)."""
    from app.api.main import create_app
    from app.core.config import load_settings

    app = create_app(
        load_settings(database_url="sqlite+aiosqlite:///:memory:", single_tenant=True),
        bootstrap=False,
    )
    groups: dict[str, list[tuple[str, str, str]]] = {}
    for path, methods in app.openapi()["paths"].items():
        for method, op in methods.items():
            text = (op.get("description") or op.get("summary") or "").strip().splitlines()
            groups.setdefault((op.get("tags") or ["misc"])[0], []).append(
                (method.upper(), path, text[0] if text else "")
            )
    lines = ["# API reference", "", "Generated from the application (`scripts/gen_docs.py`). Full request/response schemas: `frontend/openapi.json` (OpenAPI 3.1).", "",
             "Mutating calls take a JSON body (even an empty `{}`); unknown fields are rejected with 422. There is no CORS: a page on another origin cannot call this API from a browser.", ""]  # fmt: skip
    for tag in sorted(groups):
        lines += [f"## {tag}", "", "| Method | Path | What it does |", "|---|---|---|"]
        lines += [
            f"| {m} | `{p}` | {d.replace('|', '/')} |"
            for m, p, d in sorted(groups[tag], key=lambda r: (r[1], r[0]))
        ]
        lines.append("")
    return "\n".join(lines)


def main() -> None:
    docs = ROOT / "docs"
    (docs / "api-reference.md").write_text(api_reference(), encoding="utf-8", newline="\n")
    (docs / "config-reference.md").write_text(config_reference(), encoding="utf-8", newline="\n")
    (docs / "risk-rules.md").write_text(render_risk_rules(), encoding="utf-8", newline="\n")
    out = docs / "schemas"
    out.mkdir(parents=True, exist_ok=True)
    for name in out.glob("*.json"):
        name.unlink()
    for name, model in schema_models().items():
        (out / f"{name}.json").write_text(schema_json(model), encoding="utf-8", newline="\n")
    print(f"wrote config-reference.md and {len(schema_models())} schemas")


if __name__ == "__main__":
    main()
