"""A self-contained, deterministic Hnyzon for browser tests and screenshots (no network, no accounts, no real model).

    uv run python scripts/e2e_server.py --port 8765 [--keep]

Differences from production, all deliberate: a FROZEN clock (a Monday 12:00 UTC, so forex is open whatever day the tests run), the
offline demo data source, a scripted model, a throw-away SQLite database in a temp folder, and the built dashboard served at /
(run `npm run build` in frontend/ first). Everything else - composition root, pipeline, risk engine, executor, paper broker,
supervised background services - is the real thing.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

import uvicorn  # noqa: E402
from pydantic import SecretStr  # noqa: E402

from app.api.main import create_app  # noqa: E402
from app.composition import build_stack  # noqa: E402
from app.core.clock import FakeClock  # noqa: E402
from app.core.config import load_settings  # noqa: E402
from app.llm.fake import FakeLLM  # noqa: E402
from app.pipeline.archive import InMemoryArchive  # noqa: E402
from app.platform.db.session import Database  # noqa: E402
from app.platform.vault_local import LocalEncryptedVault, generate_key  # noqa: E402

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
ANALYST = json.dumps(
    {
        "headline": "range with an upward drift", "bias": "bullish",
        "claims": [{"text": "RSI is near 53", "provenance": "live"}, {"text": "momentum is mildly positive", "provenance": "model_reasoning"}],
        "event_risks": [], "advisory_levels": {"entry": None, "stop": None, "target": None},
    }
)  # fmt: skip
JUDGE = json.dumps(
    {
        "take": True, "direction": "buy", "confidence": 78, "thesis": "Analysts agree on a mild upward drift and the checklist holds.",
        "invalidation": "A close below the last swing low.", "risk_notes": "Thin liquidity into the close.", "evidence": ["technical: RSI 53", "skill: checklist satisfied"],
        "advisory_levels": None,
    }
)  # fmt: skip


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--keep", action="store_true", help="keep the temp folder")
    parser.add_argument(
        "--auth",
        choices=["none", "local"],
        default="none",
        help="local = e-mail + password + TOTP sign-in (setup code: e2e-setup-code)",
    )
    parser.add_argument(
        "--wizard",
        action="store_true",
        help="show the first-run connect screen (off for the browser tests)",
    )
    args = parser.parse_args()
    work = Path(tempfile.mkdtemp(prefix="hnyzon-e2e-"))
    url = f"sqlite+aiosqlite:///{(work / 'e2e.sqlite3').as_posix()}"
    env = {**os.environ, "HNYZON_MIGRATION_DATABASE_URL": url, "HNYZON_DATABASE_URL": url}
    subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(ROOT / "backend" / "alembic.ini"),
            "upgrade",
            "head",
        ],
        check=True,
        env=env,
        cwd=ROOT / "backend",
    )
    settings = load_settings(
        single_tenant=True, default_tenant_name="e2e", database_url=url, secret_key=SecretStr(generate_key()), data_provider="fake", unknown_resolve_delay_seconds=0,
        archive_dir=str(work / "archive"), backup_dir=str(work / "backups"), vault_file=str(work / "vault.json"), public_base_url=f"http://127.0.0.1:{args.port}",
        frontend_dir=str(ROOT / "frontend" / "dist"), embedded_dispatcher=True, supervisors_enabled=True, reconcile_interval_seconds=5,
        auth_mode=args.auth, setup_wizard_enabled=args.wizard, setup_token=SecretStr("e2e-setup-code") if args.auth == "local" else None,
    )  # fmt: skip
    clock = FakeClock(NOW)
    llm = FakeLLM(
        {
            **{a: ANALYST for a in ("technical", "sentiment", "chart", "macro")},
            "judge": JUDGE,
            "review": "{}",
        },
        model_fast="claude-sonnet-5-5",
        model_deep="claude-opus-5-5",
    )
    db = Database(url, pool_size=settings.db_pool_size, max_overflow=settings.db_max_overflow)
    stack = build_stack(
        settings,
        db,
        clock=clock,
        vault=LocalEncryptedVault(work / "vault.json", settings.secret_key),
        llm=llm,
        archive=InMemoryArchive(),
    )
    app = create_app(settings, db=db, stack=stack, run_background=True)
    seen = {"triggers": 0}

    @app.middleware("http")
    async def next_bar_per_trigger(request, call_next):  # type: ignore[no-untyped-def]
        """Each manual trigger arrives on the NEXT 15-minute bar, so repeated signals are distinct events instead of duplicates."""
        if request.method == "POST" and request.url.path == "/api/v1/triggers":
            if seen["triggers"]:
                clock.advance(minutes=15)
            seen["triggers"] += 1
        return await call_next(request)

    @app.middleware("http")
    async def new_totp_step_per_login(request, call_next):  # type: ignore[no-untyped-def]
        """The clock is frozen, and a one-time code may be used once per 30-second step: every sign-in starts a new step."""
        if request.method == "POST" and request.url.path == "/api/v1/auth/login":
            clock.advance(seconds=31)
        return await call_next(request)

    print(f"e2e server on http://127.0.0.1:{args.port} (work dir {work})", flush=True)
    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")
    finally:
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
