"""Dump the API's OpenAPI document to frontend/openapi.json (the source for the generated TypeScript types).

    uv run python scripts/gen_openapi.py          # writes frontend/openapi.json
    cd frontend && npm run gen:api                # writes frontend/src/api/schema.d.ts

``--check`` fails when the committed file is stale (used by CI).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

from app.api.main import create_app
from app.core.config import load_settings

OUT = Path(__file__).resolve().parent.parent / "frontend" / "openapi.json"


def render() -> str:
    app = create_app(
        load_settings(database_url="sqlite+aiosqlite:///:memory:", single_tenant=True),
        bootstrap=False,
    )
    return json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    text = render()
    if "--check" in sys.argv:
        if not OUT.exists() or OUT.read_text(encoding="utf-8") != text:
            print(
                "frontend/openapi.json is stale: run `uv run python scripts/gen_openapi.py` and `npm run gen:api`",
                file=sys.stderr,
            )
            raise SystemExit(1)
        print("openapi.json is up to date")
    else:
        OUT.write_text(text, encoding="utf-8")
        print(f"wrote {OUT} ({len(text)} bytes)")
