"""Per-tenant rule modules: validated on save, immutable once stored, versioned by integer (FR-M5-03)."""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import func, select

from app.core.errors import HnyzonError
from app.core.interfaces import Clock, IdGenerator
from app.platform import audit
from app.platform.db.models import RuleModuleRow
from app.platform.db.session import Database
from app.rules.sandbox import validate_source

EXAMPLES_DIR = Path(__file__).with_name("examples")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9\-]{1,63}$")


class RuleError(HnyzonError):
    code = "rule_error"


@dataclass(frozen=True)
class StoredRule:
    slug: str
    version: int
    source: str
    source_hash: str


class RuleRepository:
    def __init__(self, db: Database, clock: Clock, ids: IdGenerator) -> None:
        self._db, self._clock, self._ids = db, clock, ids

    async def add(self, tenant_id: uuid.UUID, slug: str, source: str, *, author: str) -> StoredRule:
        if not _SLUG.match(slug):
            raise RuleError(
                "slug must be lowercase letters, digits and '-' (2-64 characters)",
                missing_input="slug",
            )
        problems = validate_source(source)
        if problems:
            raise RuleError("rule rejected - " + "; ".join(problems[:4]), missing_input="source")
        digest = hashlib.sha256(source.encode()).hexdigest()
        async with self._db.session(tenant_id) as s:
            latest = (
                await s.execute(
                    select(func.max(RuleModuleRow.version)).where(RuleModuleRow.slug == slug)
                )
            ).scalar_one()
            version = (latest or 0) + 1
            s.add(RuleModuleRow(id=self._ids.new_id(), tenant_id=tenant_id, slug=slug, version=version, source=source,
                                source_hash=digest, author=author[:100], created_at=self._clock.now()))  # fmt: skip
        await audit.append(self._db, tenant_id, self._clock, self._ids, actor=author, action="rule.add_version", target=slug,
                           after={"version": version, "hash": digest})  # fmt: skip
        return StoredRule(slug, version, source, digest)

    async def get(self, tenant_id: uuid.UUID, slug: str, version: int | None = None) -> StoredRule:
        async with self._db.session(tenant_id) as s:
            q = select(RuleModuleRow).where(RuleModuleRow.slug == slug)
            q = (
                q.where(RuleModuleRow.version == version)
                if version is not None
                else q.order_by(RuleModuleRow.version.desc()).limit(1)
            )
            row = (await s.execute(q)).scalars().first()
        if row is None:
            raise RuleError(f"rule '{slug}' does not exist", missing_input="rule")
        return StoredRule(row.slug, row.version, row.source, row.source_hash)

    async def list_latest(self, tenant_id: uuid.UUID) -> list[RuleModuleRow]:
        """The newest version of every rule slug."""
        async with self._db.session(tenant_id) as s:
            rows = (
                (
                    await s.execute(
                        select(RuleModuleRow).order_by(
                            RuleModuleRow.slug, RuleModuleRow.version.desc()
                        )
                    )
                )
                .scalars()
                .all()
            )
        newest: dict[str, RuleModuleRow] = {}
        for row in rows:
            newest.setdefault(row.slug, row)
        return list(newest.values())

    async def install_examples(
        self, tenant_id: uuid.UUID, *, author: str = "system:library"
    ) -> list[str]:
        """Store the bundled example rules (idempotent: existing slugs are left alone)."""
        created: list[str] = []
        for path in sorted(EXAMPLES_DIR.glob("*.rule")):
            slug = path.stem.replace("_", "-")
            try:
                await self.get(tenant_id, slug)
            except RuleError:
                await self.add(tenant_id, slug, path.read_text(encoding="utf-8"), author=author)
                created.append(slug)
        return created
