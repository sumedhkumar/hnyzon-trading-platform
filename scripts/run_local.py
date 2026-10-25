"""Start Hnyzon on this PC: ``uv run python scripts/run_local.py`` (or double-click run_app.bat).

First run creates ``.local/`` (database, encrypted vault, and the key that protects it), applies the migrations and opens
the dashboard. The first screen asks you to connect MetaTrader 5 and TradingView; after that it starts with default limits
and a starter strategy. Real-money trading stays off. Everything is a normal setting you can override with HNYZON_* variables.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ROOT / ".local"


def _secret_key() -> str:
    key_file = LOCAL / "secret.key"
    if not key_file.is_file():
        from cryptography.fernet import Fernet

        key_file.write_text(Fernet.generate_key().decode())
    return key_file.read_text().strip()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    LOCAL.mkdir(exist_ok=True)
    defaults = {
        "HNYZON_SINGLE_TENANT": "true",
        "HNYZON_SECRET_KEY": _secret_key(),
        "HNYZON_DATABASE_URL": f"sqlite+aiosqlite:///{(LOCAL / 'hnyzon.sqlite3').as_posix()}",
        "HNYZON_VAULT_FILE": str(LOCAL / "vault.json"),
        "HNYZON_ARCHIVE_DIR": str(LOCAL / "archive"),
        "HNYZON_BACKUP_DIR": str(LOCAL / "backups"),
        "HNYZON_PUBLIC_BASE_URL": f"http://127.0.0.1:{args.port}",
    }
    for name, value in defaults.items():
        os.environ.setdefault(name, value)
    os.environ.setdefault("HNYZON_MIGRATION_DATABASE_URL", os.environ["HNYZON_DATABASE_URL"])
    if not (ROOT / "frontend" / "dist" / "index.html").is_file():
        print("The dashboard is not built yet: run `npm run build` in frontend/ first.")
    subprocess.run([sys.executable, "-m", "alembic", "-c", str(ROOT / "backend" / "alembic.ini"), "upgrade", "head"], check=True, cwd=ROOT / "backend")
    sys.path.insert(0, str(ROOT / "backend"))
    import uvicorn

    if not args.no_browser:
        threading.Timer(3.0, webbrowser.open, args=[f"http://127.0.0.1:{args.port}"]).start()
    uvicorn.run("app.api.main:create_production_app", factory=True, host="127.0.0.1", port=args.port, loop="asyncio", log_level="info")


if __name__ == "__main__":
    main()
