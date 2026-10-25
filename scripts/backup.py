"""Backup / verify / restore / drill CLI (FR-M12-07).  See docs/runbook-dr.md.

    uv run python scripts/backup.py backup  --dir ./backups [--url URL] [--encrypt-key KEY]
    uv run python scripts/backup.py verify  <backup file>
    uv run python scripts/backup.py restore <backup file> --to ./data/restored.sqlite3 [--decrypt-key KEY]
    uv run python scripts/backup.py drill   --workdir ./drill [--url URL]
    uv run python scripts/backup.py prune   --dir ./backups --keep 14

``--url`` defaults to ``HNYZON_DATABASE_URL``. The exit code is non-zero on any failure so cron/CI notice.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

from app.core.clock import SystemClock
from app.platform import backup as bk


def _url(args: argparse.Namespace) -> str:
    url = args.url or os.environ.get("HNYZON_DATABASE_URL")
    if not url:
        raise SystemExit("no database: pass --url or set HNYZON_DATABASE_URL")
    return str(url)


async def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup")
    b.add_argument("--dir", type=Path, required=True)
    b.add_argument("--url")
    b.add_argument("--encrypt-key")
    v = sub.add_parser("verify")
    v.add_argument("file", type=Path)
    r = sub.add_parser("restore")
    r.add_argument("file", type=Path)
    r.add_argument("--to", type=Path, required=True)
    r.add_argument("--decrypt-key")
    r.add_argument("--overwrite", action="store_true")
    d = sub.add_parser("drill")
    d.add_argument("--workdir", type=Path, required=True)
    d.add_argument("--url")
    d.add_argument("--encrypt-key")
    p = sub.add_parser("prune")
    p.add_argument("--dir", type=Path, required=True)
    p.add_argument("--keep", type=int, default=14)
    args = parser.parse_args(argv)
    try:
        if args.cmd == "backup":
            info = await bk.backup(
                _url(args), args.dir, SystemClock(), encrypt_key=args.encrypt_key
            )
            print(f"backup written: {info.path} ({info.size} bytes, sha256 {info.sha256[:16]}...)")
        elif args.cmd == "verify":
            info = bk.verify(args.file)
            print(
                f"OK: {info.path.name} matches its manifest ({info.kind}, {info.size} bytes, created {info.created_at})"
            )
        elif args.cmd == "restore":
            target = bk.restore_sqlite(
                args.file, args.to, decrypt_key=args.decrypt_key, overwrite=args.overwrite
            )
            print(f"restored to {target}")
        elif args.cmd == "drill":
            report = await bk.drill(
                _url(args), args.workdir, SystemClock(), encrypt_key=args.encrypt_key
            )
            for table, (before, after) in sorted(report.tables.items()):
                print(f"  {'ok ' if before == after else 'BAD'} {table}: {before} -> {after}")
            for tenant, ok in report.audit_chains.items():
                print(f"  {'ok ' if ok else 'BAD'} audit chain {tenant}")
            print("PASS" if report.ok else "FAIL: " + "; ".join(report.problems))
            return 0 if report.ok else 1
        elif args.cmd == "prune":
            removed = bk.prune(args.dir, args.keep)
            print(f"removed {len(removed)} old backup(s)")
    except bk.BackupError as exc:
        print(f"FAILED: {exc.message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
