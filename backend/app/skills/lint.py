"""Skill linter (FR-M4-01/03): structure and size, not meaning. Errors block saving; warnings are shown in the editor."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.skills.model import KNOWN_AGENTS, MAX_SKILL_CHARS, REQUIRED_SECTIONS, SkillDoc

MIN_SECTION_CHARS = 20
MAX_SECTION_CHARS = 8_000
WARN_SKILL_CHARS = 12_000


@dataclass(frozen=True)
class LintIssue:
    severity: Literal["error", "warning"]
    code: str
    message: str


def lint(doc: SkillDoc) -> list[LintIssue]:
    issues: list[LintIssue] = []

    def err(code: str, message: str) -> None:
        issues.append(LintIssue("error", code, message))

    def warn(code: str, message: str) -> None:
        issues.append(LintIssue("warning", code, message))

    for heading in REQUIRED_SECTIONS:
        body = doc.sections.get(heading)
        if body is None:
            err("missing_section", f"required section '## {heading}' is missing")
        elif len(body) < MIN_SECTION_CHARS:
            err(
                "empty_section",
                f"section '## {heading}' is empty or too short (< {MIN_SECTION_CHARS} characters)",
            )
        elif len(body) > MAX_SECTION_CHARS:
            err(
                "section_too_long", f"section '## {heading}' exceeds {MAX_SECTION_CHARS} characters"
            )
    for heading in doc.sections:
        if heading not in REQUIRED_SECTIONS:
            warn(
                "unknown_section",
                f"section '## {heading}' is not one of the standard four; it is never injected",
            )
    if len(doc.content) > MAX_SKILL_CHARS:
        err("too_large", f"skill is {len(doc.content)} characters; the cap is {MAX_SKILL_CHARS}")
    elif len(doc.content) > WARN_SKILL_CHARS:
        warn(
            "large",
            "skill is large; only the relevant sections are injected, but long skills are hard to maintain",
        )
    unknown = [a for a in doc.agents if a not in KNOWN_AGENTS]
    if unknown:
        err("unknown_agent", f"unknown agent(s) {unknown}; use {list(KNOWN_AGENTS)}")
    if not doc.agents:
        warn("no_agents", "no 'agents' listed: this skill will be offered to every agent")
    checklist = doc.sections.get("Entry checklist", "")
    if checklist and "- [" not in checklist and "\n- " not in "\n" + checklist:
        warn("checklist_format", "'## Entry checklist' should be a list of '- [ ]' items")
    return issues


def errors(issues: list[LintIssue]) -> list[LintIssue]:
    return [i for i in issues if i.severity == "error"]
