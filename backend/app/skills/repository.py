"""Per-tenant skill storage with semantic versioning, change history and rollback (FR-M4-01, FR-M4-07).

* Every save goes through the security loader (``load_skill``): a hostile or malformed skill cannot be stored.
* Versions are immutable (DB trigger) and strictly increasing; "editing" a skill adds a version.
* The ACTIVE version is a pointer on the skill. Rolling back moves the pointer, never deletes history, and the next run
  uses the previous text. Strategies bound with ``pinned=False`` follow the pointer; ``pinned=True`` freezes a version.
* Every change is written to the hash-chained audit log.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import HnyzonError
from app.core.interfaces import Clock, IdGenerator
from app.platform import audit
from app.platform.db.models import Skill, SkillVersion, StrategySkill
from app.platform.db.session import Database
from app.skills.model import SkillDoc, content_hash
from app.skills.security import load_skill
from app.skills.semver import SemVer

LIBRARY_DIR = Path(__file__).parent / "library"


class SkillNotFoundError(HnyzonError):
    code = "skill_not_found"


class SkillConflictError(HnyzonError):
    code = "skill_conflict"


@dataclass(frozen=True)
class SkillRef:
    """What a decision records about a skill it used (FR-M4-07)."""

    slug: str
    version: str
    content_hash: str

    def as_dict(self) -> dict[str, str]:
        return {"slug": self.slug, "version": self.version, "hash": self.content_hash}


@dataclass(frozen=True)
class ResolvedSkill:
    ref: SkillRef
    doc: SkillDoc


@dataclass(frozen=True)
class HistoryEntry:
    version: str
    content_hash: str
    author: str
    created_at: datetime
    active: bool


class SkillRepository:
    def __init__(self, db: Database, clock: Clock, ids: IdGenerator) -> None:
        self._db, self._clock, self._ids = db, clock, ids

    # ---- writes ---------------------------------------------------------------------------------
    async def create(self, tenant_id: uuid.UUID, text: str, *, author: str) -> ResolvedSkill:
        doc = load_skill(text)
        async with self._db.session(tenant_id) as s:
            if (
                await s.execute(select(Skill).where(Skill.slug == doc.id))
            ).scalar_one_or_none() is not None:
                raise SkillConflictError(
                    f"skill '{doc.id}' already exists; add a new version instead",
                    missing_input="slug",
                )
            skill = Skill(
                id=self._ids.new_id(),
                tenant_id=tenant_id,
                slug=doc.id,
                name=doc.name,
                active_version=doc.version,
                created_at=self._clock.now(),
            )
            s.add(skill)
            await s.flush()
            s.add(self._version_row(tenant_id, skill.id, doc, author))
        await audit.append(
            self._db,
            tenant_id,
            self._clock,
            self._ids,
            actor=author,
            action="skill.create",
            target=doc.id,
            after={"version": doc.version, "hash": doc.content_hash},
        )
        return ResolvedSkill(SkillRef(doc.id, doc.version, doc.content_hash), doc)

    async def add_version(
        self, tenant_id: uuid.UUID, text: str, *, author: str, activate: bool = True
    ) -> ResolvedSkill:
        doc = load_skill(text)
        async with self._db.session(tenant_id) as s:
            skill = await self._skill(s, doc.id)
            versions = (
                (
                    await s.execute(
                        select(SkillVersion.version).where(SkillVersion.skill_id == skill.id)
                    )
                )
                .scalars()
                .all()
            )
            latest = max((SemVer.parse(v) for v in versions), default=None)
            if latest is not None and doc.semver <= latest:
                raise SkillConflictError(
                    f"version {doc.version} is not newer than {latest}; bump the version",
                    missing_input="version",
                )
            s.add(self._version_row(tenant_id, skill.id, doc, author))
            before = skill.active_version
            if activate:
                skill.active_version = doc.version
            skill.name = doc.name
        await audit.append(self._db, tenant_id, self._clock, self._ids, actor=author, action="skill.add_version", target=doc.id,
                           before={"active": before}, after={"version": doc.version, "hash": doc.content_hash, "activated": activate})  # fmt: skip
        return ResolvedSkill(SkillRef(doc.id, doc.version, doc.content_hash), doc)

    async def set_active(
        self, tenant_id: uuid.UUID, slug: str, version: str, *, actor: str
    ) -> ResolvedSkill:
        async with self._db.session(tenant_id) as s:
            skill = await self._skill(s, slug)
            row = await self._version(s, skill.id, version)
            before, skill.active_version = skill.active_version, row.version
            doc = load_skill(row.content)
        await audit.append(self._db, tenant_id, self._clock, self._ids, actor=actor, action="skill.set_active", target=slug,
                           before={"active": before}, after={"active": version})  # fmt: skip
        return ResolvedSkill(SkillRef(slug, version, row.content_hash), doc)

    async def rollback(self, tenant_id: uuid.UUID, slug: str, *, actor: str) -> ResolvedSkill:
        """Make the version before the active one active again (FR-M4-01)."""
        history = await self.history(tenant_id, slug)
        ordered = sorted(history, key=lambda h: SemVer.parse(h.version))
        active_index = next((i for i, h in enumerate(ordered) if h.active), None)
        if active_index is None or active_index == 0:
            raise SkillConflictError(
                f"skill '{slug}' has no earlier version to roll back to", missing_input="version"
            )
        return await self.set_active(
            tenant_id, slug, ordered[active_index - 1].version, actor=actor
        )

    # ---- reads ----------------------------------------------------------------------------------
    async def get(
        self, tenant_id: uuid.UUID, slug: str, version: str | None = None
    ) -> ResolvedSkill:
        async with self._db.session(tenant_id) as s:
            skill = await self._skill(s, slug)
            wanted = version or skill.active_version
            if wanted is None:
                raise SkillNotFoundError(
                    f"skill '{slug}' has no active version", missing_input="version"
                )
            row = await self._version(s, skill.id, wanted)
            return self._resolved(slug, row)

    async def history(self, tenant_id: uuid.UUID, slug: str) -> list[HistoryEntry]:
        async with self._db.session(tenant_id) as s:
            skill = await self._skill(s, slug)
            rows = (
                (await s.execute(select(SkillVersion).where(SkillVersion.skill_id == skill.id)))
                .scalars()
                .all()
            )
            return sorted(
                (HistoryEntry(r.version, r.content_hash, r.author, r.created_at, r.version == skill.active_version) for r in rows),
                key=lambda h: SemVer.parse(h.version), reverse=True,
            )  # fmt: skip

    async def list_skills(self, tenant_id: uuid.UUID) -> list[tuple[str, str, str | None]]:
        async with self._db.session(tenant_id) as s:
            rows = (await s.execute(select(Skill).order_by(Skill.slug))).scalars().all()
            return [(r.slug, r.name, r.active_version) for r in rows]

    # ---- strategy binding (FR-M4-02) ------------------------------------------------------------
    async def bind(
        self,
        tenant_id: uuid.UUID,
        strategy_id: uuid.UUID,
        slug: str,
        *,
        version: str | None = None,
        pinned: bool = False,
    ) -> SkillRef:
        async with self._db.session(tenant_id) as s:
            skill = await self._skill(s, slug)
            row = await self._version(s, skill.id, version or skill.active_version or "")
            existing = (await s.execute(select(StrategySkill).join(SkillVersion, SkillVersion.id == StrategySkill.skill_version_id)
                                        .where(StrategySkill.strategy_id == strategy_id, SkillVersion.skill_id == skill.id))).scalars().all()  # fmt: skip
            for e in existing:
                await s.delete(e)  # one binding per skill per strategy
            s.add(
                StrategySkill(
                    strategy_id=strategy_id,
                    skill_version_id=row.id,
                    tenant_id=tenant_id,
                    pinned=pinned,
                )
            )
            ref = SkillRef(slug, row.version, row.content_hash)
        await audit.append(self._db, tenant_id, self._clock, self._ids, actor="user", action="skill.bind", target=str(strategy_id),
                           after={"slug": slug, "version": row.version, "pinned": pinned})  # fmt: skip
        return ref

    async def unbind(self, tenant_id: uuid.UUID, strategy_id: uuid.UUID, slug: str) -> None:
        async with self._db.session(tenant_id) as s:
            skill = await self._skill(s, slug)
            rows = (await s.execute(select(StrategySkill).join(SkillVersion, SkillVersion.id == StrategySkill.skill_version_id)
                                    .where(StrategySkill.strategy_id == strategy_id, SkillVersion.skill_id == skill.id))).scalars().all()  # fmt: skip
            for r in rows:
                await s.delete(r)

    async def bound_skills(
        self, tenant_id: uuid.UUID, strategy_id: uuid.UUID
    ) -> list[ResolvedSkill]:
        """The skills a run of this strategy uses RIGHT NOW (unpinned bindings follow the active pointer)."""
        out: list[ResolvedSkill] = []
        async with self._db.session(tenant_id) as s:
            bindings = (
                (
                    await s.execute(
                        select(StrategySkill).where(StrategySkill.strategy_id == strategy_id)
                    )
                )
                .scalars()
                .all()
            )
            for b in bindings:
                bound = (
                    await s.execute(
                        select(SkillVersion).where(SkillVersion.id == b.skill_version_id)
                    )
                ).scalar_one()
                skill = (
                    await s.execute(select(Skill).where(Skill.id == bound.skill_id))
                ).scalar_one()
                row = bound
                if not b.pinned and skill.active_version and skill.active_version != bound.version:
                    row = await self._version(s, skill.id, skill.active_version)
                out.append(self._resolved(skill.slug, row))
        return sorted(out, key=lambda r: r.ref.slug)

    # ---- library --------------------------------------------------------------------------------
    async def seed_library(
        self, tenant_id: uuid.UUID, *, author: str = "system:library"
    ) -> list[str]:
        """Install the starter library (FR-M4-04). Skills that already exist are left alone (never overwritten)."""
        created: list[str] = []
        for path in sorted(LIBRARY_DIR.glob("*.md")):
            text = path.read_text(encoding="utf-8")
            doc = load_skill(text)
            try:
                await self.create(tenant_id, text, author=author)
            except SkillConflictError:
                continue
            created.append(doc.id)
        return created

    # ---- internals ------------------------------------------------------------------------------
    def _version_row(
        self, tenant_id: uuid.UUID, skill_id: uuid.UUID, doc: SkillDoc, author: str
    ) -> SkillVersion:
        return SkillVersion(id=self._ids.new_id(), tenant_id=tenant_id, skill_id=skill_id, version=doc.version, content=doc.content,
                            content_hash=doc.content_hash, author=author[:100], created_at=self._clock.now())  # fmt: skip

    @staticmethod
    def _resolved(slug: str, row: SkillVersion) -> ResolvedSkill:
        doc = load_skill(row.content)
        assert content_hash(row.content) == row.content_hash, (
            "stored skill text does not match its hash"
        )
        return ResolvedSkill(SkillRef(slug, row.version, row.content_hash), doc)

    @staticmethod
    async def _skill(s: AsyncSession, slug: str) -> Skill:
        skill = (await s.execute(select(Skill).where(Skill.slug == slug))).scalar_one_or_none()
        if skill is None:
            raise SkillNotFoundError(f"skill '{slug}' does not exist", missing_input="slug")
        return skill

    @staticmethod
    async def _version(s: AsyncSession, skill_id: uuid.UUID, version: str) -> SkillVersion:
        row = (
            await s.execute(
                select(SkillVersion).where(
                    SkillVersion.skill_id == skill_id, SkillVersion.version == version
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise SkillNotFoundError(f"version {version!r} does not exist", missing_input="version")
        return row
