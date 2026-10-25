"""Skill documents (PRD M4): YAML front matter + four fixed sections. Skills are CONTENT, never code."""

from __future__ import annotations

import hashlib
import re
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.errors import HnyzonError
from app.skills.semver import InvalidVersionError, SemVer

REQUIRED_SECTIONS = ("Concepts", "Entry checklist", "Do not trade when", "Output expectations")
KNOWN_AGENTS = ("technical", "sentiment", "chart", "macro", "judge", "review")
MAX_SKILL_CHARS = 20_000
_SLUG = re.compile(r"^[a-z0-9][a-z0-9\-]{1,63}$")
_FRONT = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.DOTALL)
_FRONT_KEYS = frozenset({"id", "name", "version", "applies_to", "agents", "owner"})
_APPLIES_KEYS = frozenset({"markets", "timeframes"})
_HEADING = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)


class SkillFormatError(HnyzonError):
    code = "skill_format"


class AppliesTo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    markets: tuple[str, ...] = ()  # empty = any
    timeframes: tuple[str, ...] = ()  # empty = any


class SkillDoc(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str
    name: str = Field(min_length=3, max_length=120)
    version: str
    applies_to: AppliesTo = AppliesTo()
    agents: tuple[str, ...] = ()
    owner: str = "user"
    sections: dict[str, str]
    content: str
    content_hash: str

    @field_validator("id")
    @classmethod
    def _slug(cls, v: str) -> str:
        if not _SLUG.match(v):
            raise ValueError("id must be a lowercase slug (a-z, 0-9, '-'), 2-64 characters")
        return v

    @field_validator("version")
    @classmethod
    def _semver(cls, v: str) -> str:
        SemVer.parse(v)
        return v

    @property
    def semver(self) -> SemVer:
        return SemVer.parse(self.version)


def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def split_sections(body: str) -> dict[str, str]:
    """``## Heading`` blocks -> {heading: text}. Text before the first heading is ignored by design."""
    matches = list(_HEADING.finditer(body))
    out: dict[str, str] = {}
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        title = m.group(1).strip()
        if title in out:
            raise SkillFormatError(f"duplicate section '{title}'", missing_input="sections")
        out[title] = body[m.end() : end].strip()
    return out


def parse_skill(text: str) -> SkillDoc:
    """Parse a skill file; raises ``SkillFormatError`` with a precise reason. Does NOT lint or security-scan."""
    match = _FRONT.match(text.replace("\r\n", "\n"))
    if match is None:
        raise SkillFormatError(
            "a skill must start with a '---' YAML front matter block", missing_input="front_matter"
        )
    try:
        meta: Any = yaml.safe_load(match.group(1))  # safe_load: no python objects, no code
    except yaml.YAMLError as exc:
        raise SkillFormatError(
            f"front matter is not valid YAML ({type(exc).__name__})", missing_input="front_matter"
        ) from None
    if not isinstance(meta, dict):
        raise SkillFormatError("front matter must be a mapping", missing_input="front_matter")
    unknown = sorted(set(meta) - _FRONT_KEYS)
    applies = meta.get("applies_to") or {}
    if not isinstance(applies, dict):
        raise SkillFormatError(
            "invalid skill metadata: applies_to must be a mapping", missing_input="front_matter"
        )
    unknown += [f"applies_to.{k}" for k in sorted(set(applies) - _APPLIES_KEYS)]
    if unknown:  # unknown keys are a place to hide instructions: reject rather than ignore
        raise SkillFormatError(
            f"invalid skill metadata: unknown key(s) {unknown}", missing_input="front_matter"
        )
    try:
        sections = split_sections(match.group(2))
        return SkillDoc(
            id=str(meta.get("id", "")), name=str(meta.get("name", "")), version=str(meta.get("version", "")),
            applies_to=AppliesTo(
                markets=tuple(str(x) for x in applies.get("markets", ()) or ()),
                timeframes=tuple(str(x).upper() for x in applies.get("timeframes", ()) or ()),
            ),
            agents=tuple(str(a) for a in meta.get("agents") or ()), owner=str(meta.get("owner", "user")),
            sections=sections, content=text, content_hash=content_hash(text),
        )  # fmt: skip
    except InvalidVersionError as exc:
        raise SkillFormatError(exc.message, missing_input="version") from None
    except ValueError as exc:  # pydantic validation
        raise SkillFormatError(
            f"invalid skill metadata: {exc}", missing_input="front_matter"
        ) from None
