"""SkillDiffProposal (FR-M4-06): the third brain PROPOSES, a human DISPOSES.

A proposal is a unified diff against a specific base version plus the evidence (trade ids) that motivated it. Nothing
changes until a person approves it: approval re-validates the patched text through the full security loader, creates a NEW
version (history is never rewritten) and activates it. Approvers that look like automation (``system:``, ``agent:``,
``llm:``, ``bot:``) are refused, so no pipeline can self-approve its own change.
"""

from __future__ import annotations

import difflib
import re
import uuid
from dataclasses import dataclass

from sqlalchemy import select

from app.core.errors import HnyzonError
from app.core.interfaces import Clock, IdGenerator
from app.platform import audit
from app.platform.actors import is_automated
from app.platform.db.models import Skill, SkillDiffProposalRow
from app.platform.db.session import Database
from app.skills.repository import (
    ResolvedSkill,
    SkillConflictError,
    SkillNotFoundError,
    SkillRepository,
)
from app.skills.security import load_skill
from app.skills.semver import SemVer

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_VERSION_LINE = re.compile(r"(?m)^version:\s*\S+\s*$")


class ProposalError(HnyzonError):
    code = "skill_proposal"


class DiffApplyError(ProposalError):
    pass


@dataclass(frozen=True)
class Proposal:
    id: uuid.UUID
    slug: str
    base_version: str
    diff: str
    summary: str
    evidence_trade_ids: tuple[str, ...]
    status: str
    proposed_by: str
    decided_by: str | None = None
    resulting_version: str | None = None


def make_diff(old: str, new: str, *, name: str = "skill.md") -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            f"a/{name}",
            f"b/{name}",
            n=2,
        )
    )


def apply_diff(base: str, diff: str) -> str:
    """Apply a unified diff STRICTLY: every context and removed line must match the base exactly, or it fails."""
    lines = base.splitlines(keepends=True)
    out: list[str] = []
    pos = 0
    diff_lines = diff.splitlines(keepends=True)
    i = 0
    while i < len(diff_lines) and not diff_lines[i].startswith("@@"):
        i += 1  # skip ---/+++ headers
    if i >= len(diff_lines):
        raise DiffApplyError("the diff contains no hunks", missing_input="diff")
    while i < len(diff_lines):
        m = _HUNK.match(diff_lines[i])
        if m is None:
            raise DiffApplyError(
                f"malformed hunk header: {diff_lines[i].strip()[:60]!r}", missing_input="diff"
            )
        start = int(m.group(1)) - 1 if int(m.group(2) or 1) > 0 else int(m.group(1))
        if start < pos:
            raise DiffApplyError("hunks overlap or are out of order", missing_input="diff")
        out.extend(lines[pos:start])
        pos = start
        i += 1
        while i < len(diff_lines) and not diff_lines[i].startswith("@@"):
            line = diff_lines[i]
            tag, text = line[:1], line[1:]
            if tag == "\\":  # "\ No newline at end of file"
                i += 1
                continue
            if tag in (" ", "-"):
                if pos >= len(lines) or lines[pos].rstrip("\n") != text.rstrip("\n"):
                    raise DiffApplyError(
                        f"the diff does not match the base text near line {pos + 1}",
                        missing_input="diff",
                    )
                if tag == " ":
                    out.append(lines[pos])
                pos += 1
            elif tag == "+":
                out.append(text if text.endswith("\n") else text + "\n")
            else:
                raise DiffApplyError(
                    f"unexpected diff line {line.strip()[:40]!r}", missing_input="diff"
                )
            i += 1
    out.extend(lines[pos:])
    return "".join(out)


class SkillProposalService:
    def __init__(self, db: Database, repo: SkillRepository, clock: Clock, ids: IdGenerator) -> None:
        self._db, self._repo, self._clock, self._ids = db, repo, clock, ids

    async def propose(
        self,
        tenant_id: uuid.UUID,
        slug: str,
        *,
        proposed_by: str,
        evidence_trade_ids: list[str],
        summary: str = "",
        new_text: str | None = None,
        diff: str | None = None,
        base_version: str | None = None,
    ) -> Proposal:
        """Store a proposal. The patched text must already pass the security loader - a hostile suggestion is refused here."""
        if (new_text is None) == (diff is None):
            raise ProposalError("give exactly one of new_text or diff", missing_input="diff")
        if not evidence_trade_ids:
            raise ProposalError(
                "a proposal needs the trades that motivated it (evidence)", missing_input="evidence"
            )
        base = await self._repo.get(tenant_id, slug, base_version)
        patch = (
            diff
            if diff is not None
            else make_diff(base.doc.content, new_text or "", name=f"{slug}.md")
        )
        patched = apply_diff(base.doc.content, patch)
        load_skill(patched)  # SkillRejectedError / SkillFormatError propagate
        async with self._db.session(tenant_id) as s:
            skill = (await s.execute(select(Skill).where(Skill.slug == slug))).scalar_one()
            row = SkillDiffProposalRow(
                id=self._ids.new_id(), tenant_id=tenant_id, skill_id=skill.id, base_version=base.ref.version, diff=patch,
                summary=summary[:2000], evidence_trade_ids=list(evidence_trade_ids), status="proposed",
                proposed_by=proposed_by[:100], created_at=self._clock.now(),
            )  # fmt: skip
            s.add(row)
            await s.flush()
            proposal = self._to_proposal(slug, row)
        await audit.append(self._db, tenant_id, self._clock, self._ids, actor=proposed_by, action="skill.propose", target=slug,
                           after={"proposal": str(proposal.id), "base": base.ref.version, "evidence": len(evidence_trade_ids)})  # fmt: skip
        return proposal

    async def approve(
        self, tenant_id: uuid.UUID, proposal_id: uuid.UUID, *, approver: str
    ) -> ResolvedSkill:
        if is_automated(approver):
            raise ProposalError(
                "a proposal can only be approved by a person, not by automation",
                missing_input="approver",
            )
        async with self._db.session(tenant_id) as s:
            row = await self._row(s, proposal_id)
            if row.status != "proposed":
                raise ProposalError(f"proposal is already {row.status}", missing_input="status")
            skill = (await s.execute(select(Skill).where(Skill.id == row.skill_id))).scalar_one()
            slug, base_version, diff = skill.slug, row.base_version, row.diff
        history = await self._repo.history(tenant_id, slug)
        latest = max((SemVer.parse(h.version) for h in history), default=SemVer(0, 0, 0))
        if SemVer.parse(base_version) != latest:
            await self._set_status(tenant_id, proposal_id, "stale", approver, None)
            raise SkillConflictError(
                f"the skill moved on to {latest} since this proposal was made on {base_version}; re-propose",
                missing_input="base_version",
            )
        base = await self._repo.get(tenant_id, slug, base_version)
        patched = apply_diff(base.doc.content, diff)
        bumped = _VERSION_LINE.sub(f"version: {latest.bump('minor')}", patched, count=1)
        created = await self._repo.add_version(
            tenant_id, bumped, author=f"approved:{approver}", activate=True
        )
        await self._set_status(tenant_id, proposal_id, "approved", approver, created.ref.version)
        await audit.append(self._db, tenant_id, self._clock, self._ids, actor=approver, action="skill.approve_proposal", target=slug,
                           after={"proposal": str(proposal_id), "version": created.ref.version})  # fmt: skip
        return created

    async def reject(
        self, tenant_id: uuid.UUID, proposal_id: uuid.UUID, *, actor: str, reason: str = ""
    ) -> None:
        if is_automated(actor):
            raise ProposalError("only a person can reject a proposal", missing_input="actor")
        await self._set_status(tenant_id, proposal_id, "rejected", actor, None)
        await audit.append(self._db, tenant_id, self._clock, self._ids, actor=actor, action="skill.reject_proposal", target=str(proposal_id), after={"reason": reason[:500]})  # fmt: skip

    async def get(self, tenant_id: uuid.UUID, proposal_id: uuid.UUID) -> Proposal:
        async with self._db.session(tenant_id) as s:
            row = await self._row(s, proposal_id)
            skill = (await s.execute(select(Skill).where(Skill.id == row.skill_id))).scalar_one()
            return self._to_proposal(skill.slug, row)

    async def pending(self, tenant_id: uuid.UUID) -> list[Proposal]:
        async with self._db.session(tenant_id) as s:
            rows = (
                (
                    await s.execute(
                        select(SkillDiffProposalRow)
                        .where(SkillDiffProposalRow.status == "proposed")
                        .order_by(SkillDiffProposalRow.created_at)
                    )
                )
                .scalars()
                .all()
            )
            out = []
            for r in rows:
                skill = (await s.execute(select(Skill).where(Skill.id == r.skill_id))).scalar_one()
                out.append(self._to_proposal(skill.slug, r))
            return out

    async def _set_status(
        self,
        tenant_id: uuid.UUID,
        proposal_id: uuid.UUID,
        status: str,
        actor: str,
        version: str | None,
    ) -> None:
        async with self._db.session(tenant_id) as s:
            row = await self._row(s, proposal_id)
            if row.status != "proposed":
                raise ProposalError(f"proposal is already {row.status}", missing_input="status")
            row.status, row.decided_by, row.decided_at, row.resulting_version = (
                status,
                actor[:100],
                self._clock.now(),
                version,
            )

    @staticmethod
    async def _row(s, proposal_id: uuid.UUID) -> SkillDiffProposalRow:  # type: ignore[no-untyped-def]
        row = (
            await s.execute(
                select(SkillDiffProposalRow).where(SkillDiffProposalRow.id == proposal_id)
            )
        ).scalar_one_or_none()
        if row is None:
            raise SkillNotFoundError("proposal not found", missing_input="proposal")
        return row  # type: ignore[no-any-return]

    @staticmethod
    def _to_proposal(slug: str, r: SkillDiffProposalRow) -> Proposal:
        return Proposal(r.id, slug, r.base_version, r.diff, r.summary, tuple(str(x) for x in r.evidence_trade_ids), r.status,
                        r.proposed_by, r.decided_by, r.resulting_version)  # fmt: skip
