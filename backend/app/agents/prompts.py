"""Versioned prompt templates (FR-M3-10).

Templates live as files in ``app/agents/prompt_templates/*.md`` with semver front matter and ``## system`` / ``## user`` sections.
Every run stores ``name@version`` plus a hash of the rendered text, so a verdict can be reproduced and a prompt change is
visible in analytics. Placeholders are ``{{name}}``; a missing value is an error, never an empty string.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from app.core.errors import HnyzonError
from app.core.models.ops import LLMTier
from app.skills.semver import InvalidVersionError, SemVer

PROMPT_DIR = Path(__file__).parent / "prompt_templates"
_PLACEHOLDER = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")
_FRONT = re.compile(r"\A---\s*\n(.*?)\n---\s*\n(.*)\Z", re.DOTALL)
_SECTION = re.compile(r"^##\s+(system|user)\s*$", re.MULTILINE)


class PromptError(HnyzonError):
    code = "prompt_error"


@dataclass(frozen=True)
class PromptTemplate:
    name: str
    version: str
    tier: LLMTier
    system: str
    user: str

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}"

    @property
    def placeholders(self) -> frozenset[str]:
        return frozenset(_PLACEHOLDER.findall(self.system + self.user))


@dataclass(frozen=True)
class RenderedPrompt:
    system: str
    user: str
    version: str  # name@semver
    text_hash: str  # sha256 of system + user as sent (before redaction)


def parse_template(text: str, *, source: str = "<memory>") -> PromptTemplate:
    m = _FRONT.match(text.replace("\r\n", "\n"))
    if m is None:
        raise PromptError(f"{source}: a prompt template needs a front matter block")
    meta = yaml.safe_load(m.group(1)) or {}
    for key in ("name", "version", "tier"):
        if key not in meta:
            raise PromptError(f"{source}: front matter is missing '{key}'")
    try:
        SemVer.parse(str(meta["version"]))
    except InvalidVersionError as exc:
        raise PromptError(f"{source}: {exc.message}") from None
    if meta["tier"] not in ("fast", "deep"):
        raise PromptError(f"{source}: tier must be fast or deep")
    parts = _SECTION.split(m.group(2))
    # split() with a capture group yields: [preamble, 'system', body, 'user', body]
    sections = dict(zip(parts[1::2], parts[2::2], strict=False))
    if set(sections) != {"system", "user"}:
        raise PromptError(f"{source}: needs exactly '## system' and '## user' sections")
    return PromptTemplate(
        str(meta["name"]),
        str(meta["version"]),
        meta["tier"],
        sections["system"].strip(),
        sections["user"].strip(),
    )


class PromptRegistry:
    def __init__(self, templates: dict[str, PromptTemplate] | None = None) -> None:
        self._templates = templates if templates is not None else self._load(PROMPT_DIR)

    @staticmethod
    def _load(directory: Path) -> dict[str, PromptTemplate]:
        out: dict[str, PromptTemplate] = {}
        for path in sorted(directory.glob("*.md")):
            template = parse_template(path.read_text(encoding="utf-8"), source=path.name)
            if template.name != path.stem:
                raise PromptError(
                    f"{path.name}: front matter name '{template.name}' must equal the file name"
                )
            out[template.name] = template
        return out

    def get(self, name: str) -> PromptTemplate:
        try:
            return self._templates[name]
        except KeyError:
            raise PromptError(f"unknown prompt template {name!r}") from None

    def names(self) -> list[str]:
        return sorted(self._templates)

    def render(self, name: str, **values: str) -> RenderedPrompt:
        t = self.get(name)
        missing = t.placeholders - set(values)
        if missing:
            raise PromptError(f"prompt {t.ref} needs values for {sorted(missing)}")

        def fill(text: str) -> str:
            return _PLACEHOLDER.sub(lambda m: values[m.group(1)], text)

        system, user = fill(t.system), fill(t.user)
        digest = hashlib.sha256(f"{t.ref}\n{system}\n{user}".encode()).hexdigest()
        return RenderedPrompt(system, user, t.ref, digest)
