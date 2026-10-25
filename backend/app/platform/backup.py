"""Backups with a tested restore (FR-M12-07).

A backup is a single file plus a ``.manifest.json`` (creation time, kind, size, SHA-256, schema revision, source with the password
removed). SQLite uses the engine's online backup API (a consistent snapshot while the app runs); Postgres uses ``pg_dump
--format=custom`` with credentials passed through ``PG*`` environment variables (never on the command line). Backups may be
encrypted with a Fernet key (``encrypt_key``); an encrypted backup is useless without that key, so keep the key apart from the
backup. ``verify`` re-hashes; ``restore`` refuses to overwrite an existing database unless told to; ``drill`` proves the whole
loop (backup -> restore into a scratch database -> compare row counts and verify every tenant's audit hash chain).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import func, select
from sqlalchemy.engine import make_url

from app.core.errors import HnyzonError
from app.core.interfaces import Clock
from app.platform import audit
from app.platform.db.models import Base, Tenant
from app.platform.db.session import Database


class BackupError(HnyzonError):
    code = "backup_error"


@dataclass(frozen=True)
class BackupInfo:
    path: Path
    kind: str  # sqlite | postgres
    size: int
    sha256: str
    created_at: str
    encrypted: bool
    schema_revision: str | None
    source: str

    @property
    def manifest_path(self) -> Path:
        return self.path.with_name(self.path.name + ".manifest.json")


@dataclass
class DrillReport:
    ok: bool
    tables: dict[str, tuple[int, int]] = field(
        default_factory=dict
    )  # table -> (source rows, restored rows)
    audit_chains: dict[str, bool] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)


def _kind(url: str) -> str:
    scheme = make_url(url).get_backend_name()
    if scheme == "sqlite":
        return "sqlite"
    if scheme in ("postgresql", "postgres"):
        return "postgres"
    raise BackupError(f"unsupported database for backup: {scheme}")


def sqlite_path(url: str) -> Path:
    parsed = make_url(url)
    if not parsed.database or parsed.database == ":memory:":
        raise BackupError("an in-memory SQLite database cannot be backed up")
    return Path(unquote(parsed.database))


def safe_source(url: str) -> str:
    return make_url(url).render_as_string(hide_password=True)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _pg_env(url: str) -> dict[str, str]:
    u = make_url(url)
    env = {
        **os.environ,
        "PGHOST": u.host or "localhost",
        "PGPORT": str(u.port or 5432),
        "PGDATABASE": u.database or "",
    }
    if u.username:
        env["PGUSER"] = u.username
    if u.password:
        env["PGPASSWORD"] = u.password
    return env


def _find(tool: str) -> str:
    found = shutil.which(tool)
    if found is None:
        raise BackupError(
            f"{tool} was not found on PATH; install the PostgreSQL client tools to back up Postgres"
        )
    return found


def _revision(sqlite_file: Path | None) -> str | None:
    if sqlite_file is None:
        return None
    try:
        with contextlib.closing(sqlite3.connect(sqlite_file)) as conn:
            row = conn.execute("select version_num from alembic_version").fetchone()
        return str(row[0]) if row else None
    except sqlite3.Error:
        return None


async def backup(
    url: str,
    dest_dir: Path,
    clock: Clock,
    *,
    encrypt_key: str | None = None,
    pg_revision: str | None = None,
) -> BackupInfo:
    """Write a backup of ``url`` into ``dest_dir`` and return its manifest."""
    kind = _kind(url)
    stamp = clock.now().strftime("%Y%m%dT%H%M%SZ")
    return await asyncio.to_thread(
        _write_backup, url, kind, dest_dir, stamp, clock.now().isoformat(), encrypt_key, pg_revision
    )


def _write_backup(
    url: str,
    kind: str,
    dest_dir: Path,
    stamp: str,
    created_at: str,
    encrypt_key: str | None,
    pg_revision: str | None,
) -> BackupInfo:
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / f"hnyzon-{kind}-{stamp}.{'sqlite3' if kind == 'sqlite' else 'dump'}"
    if kind == "sqlite":
        _sqlite_backup(sqlite_path(url), target)
        revision = _revision(target)
    else:
        _pg_dump(url, target)
        revision = pg_revision
    if encrypt_key:
        encrypted = target.with_name(target.name + ".enc")
        encrypted.write_bytes(Fernet(encrypt_key.encode()).encrypt(target.read_bytes()))
        target.unlink()
        target = encrypted
    info = BackupInfo(
        target,
        kind,
        target.stat().st_size,
        _sha256(target),
        created_at,
        bool(encrypt_key),
        revision,
        safe_source(url),
    )
    info.manifest_path.write_text(
        json.dumps({**info.__dict__, "path": target.name}, default=str, indent=2), encoding="utf-8"
    )
    return info


def _sqlite_backup(src: Path, dest: Path) -> None:
    if not src.exists():
        raise BackupError(f"database file {src} does not exist")
    source, target = sqlite3.connect(src), sqlite3.connect(dest)
    try:
        source.backup(target)  # consistent even while writers are active
    finally:
        target.close()
        source.close()


def _pg_dump(url: str, dest: Path) -> None:
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [_find("pg_dump"), "--format=custom", "--no-owner", f"--file={dest}"],
        env=_pg_env(url),
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise BackupError(f"pg_dump failed (exit {result.returncode})")


def load_manifest(path: Path) -> BackupInfo:
    manifest = path.with_name(path.name + ".manifest.json")
    if not manifest.exists():
        raise BackupError(f"no manifest next to {path.name}")
    raw = json.loads(manifest.read_text(encoding="utf-8"))
    return BackupInfo(
        path,
        raw["kind"],
        raw["size"],
        raw["sha256"],
        raw["created_at"],
        raw["encrypted"],
        raw.get("schema_revision"),
        raw["source"],
    )


def verify(path: Path) -> BackupInfo:
    """Re-hash a backup against its manifest. Raises ``BackupError`` on any difference."""
    info = load_manifest(path)
    if not path.exists():
        raise BackupError("backup file is missing")
    if path.stat().st_size != info.size or _sha256(path) != info.sha256:
        raise BackupError("backup does not match its manifest (corrupted or tampered)")
    return info


def restore_sqlite(
    backup_file: Path, target: Path, *, decrypt_key: str | None = None, overwrite: bool = False
) -> Path:
    info = verify(backup_file)
    if info.kind != "sqlite":
        raise BackupError("this is not a SQLite backup")
    if target.exists() and not overwrite:
        raise BackupError(
            f"{target} already exists; restore into a new path or pass overwrite=True"
        )
    data = backup_file.read_bytes()
    if info.encrypted:
        if not decrypt_key:
            raise BackupError("this backup is encrypted; a key is required")
        try:
            data = Fernet(decrypt_key.encode()).decrypt(data)
        except InvalidToken:
            raise BackupError("wrong key for this encrypted backup") from None
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=target.parent, suffix=".restore")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        with contextlib.closing(sqlite3.connect(tmp)) as conn:
            if conn.execute("pragma integrity_check").fetchone() != ("ok",):
                raise BackupError("restored database failed SQLite's integrity check")
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    return target


def restore_postgres(backup_file: Path, url: str, *, clean: bool = False) -> None:
    info = verify(backup_file)
    if info.kind != "postgres" or info.encrypted:
        raise BackupError("expected an unencrypted Postgres dump (decrypt it first)")
    cmd = [_find("pg_restore"), "--no-owner", "--exit-on-error"]
    if clean:
        cmd += ["--clean", "--if-exists"]
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [*cmd, f"--dbname={make_url(url).database}", str(backup_file)],
        env=_pg_env(url),
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise BackupError(f"pg_restore failed (exit {result.returncode})")


async def _counts(db: Database) -> dict[str, int]:
    counts: dict[str, int] = {}
    async with db.engine.connect() as conn:
        for name, table in Base.metadata.tables.items():
            counts[name] = int(
                (await conn.execute(select(func.count()).select_from(table))).scalar_one()
            )
    return counts


async def drill(
    url: str, workdir: Path, clock: Clock, *, encrypt_key: str | None = None
) -> DrillReport:
    """The restore drill (SQLite): back up, restore into a scratch file, compare every table, verify every audit chain."""
    if _kind(url) != "sqlite":
        raise BackupError(
            "the automated drill covers SQLite; for Postgres follow docs/runbook-dr.md"
        )
    report = DrillReport(ok=False)
    info = await backup(url, workdir / "backups", clock, encrypt_key=encrypt_key)
    restored = restore_sqlite(
        info.path, workdir / "restored.sqlite3", decrypt_key=encrypt_key, overwrite=True
    )
    source, copy = Database(url), Database(f"sqlite+aiosqlite:///{restored.as_posix()}")
    try:
        before, after = await _counts(source), await _counts(copy)
        report.tables = {t: (before[t], after.get(t, -1)) for t in before}
        report.problems += [
            f"{t}: {b} rows in the source, {a} in the restore"
            for t, (b, a) in report.tables.items()
            if b != a
        ]
        async with copy.admin_session() as admin:
            tenants = [r[0] for r in (await admin.execute(select(Tenant.id))).all()]
        for tenant in tenants:
            async with copy.session(tenant) as s:
                result = await audit.AuditLog(s, clock, _NoIds()).verify()
            report.audit_chains[str(tenant)] = result.ok
            if not result.ok:
                report.problems.append(
                    f"audit chain of tenant {tenant} is broken in the restore: {result.reason}"
                )
    finally:
        await source.dispose()
        await copy.dispose()
    report.ok = not report.problems
    return report


class _NoIds:
    def new_id(self) -> uuid.UUID:  # verify() never creates rows
        raise AssertionError("verify must not create ids")


def prune(dest_dir: Path, keep: int) -> list[Path]:
    """Delete all but the newest ``keep`` backups (and their manifests). Returns what was removed."""
    files = sorted(
        (p for p in dest_dir.glob("hnyzon-*") if not p.name.endswith(".manifest.json")),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    removed = []
    for old in files[keep:]:
        old.unlink()
        old.with_name(old.name + ".manifest.json").unlink(missing_ok=True)
        removed.append(old)
    return removed
