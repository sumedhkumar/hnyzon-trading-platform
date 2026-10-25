"""Section-level retrieval (FR-M4-02): inject only what an agent needs, never the whole file.

Selection:
1. a skill applies when its ``applies_to`` matches the instrument's market type and the timeframe (empty = any) and the
   agent is in its ``agents`` list (empty = any);
2. each agent gets the sections that serve its job (``AGENT_SECTIONS``);
3. under a character budget, sections are dropped lowest-priority first ("Do not trade when" is the last to go).

The output records exactly which skill versions were injected so the decision can store them (FR-M4-07).
"""

from __future__ import annotations

from dataclasses import dataclass

from app.skills.repository import ResolvedSkill, SkillRef

AGENT_SECTIONS: dict[str, tuple[str, ...]] = {
    "technical": ("Concepts", "Entry checklist", "Do not trade when"),
    "chart": ("Concepts", "Entry checklist", "Do not trade when"),
    "sentiment": ("Do not trade when", "Output expectations"),
    "macro": ("Do not trade when", "Output expectations"),
    "judge": ("Entry checklist", "Do not trade when", "Output expectations", "Concepts"),
    "review": ("Concepts", "Entry checklist", "Output expectations"),
}
DROP_ORDER = (
    "Concepts",
    "Output expectations",
    "Entry checklist",
    "Do not trade when",
)  # first dropped -> last dropped
MARKET_ALIASES: dict[str, frozenset[str]] = {
    "forex": frozenset({"forex", "metal"}),
    "metal": frozenset({"metal"}),
    "metals": frozenset({"metal"}),
    "crypto": frozenset({"crypto_spot", "crypto_perp"}),
    "equity": frozenset({"equity"}),
    "equities": frozenset({"equity"}),
    "futures": frozenset({"futures"}),
    "options": frozenset({"options"}),
    "india": frozenset({"equity", "futures", "options"}),
}


@dataclass(frozen=True)
class SkillContext:
    text: str
    refs: tuple[SkillRef, ...]
    sections: tuple[tuple[str, str], ...]  # (slug, heading) actually injected
    dropped: tuple[tuple[str, str], ...] = ()  # removed to fit the budget

    @property
    def empty(self) -> bool:
        return not self.sections


def applies(skill: ResolvedSkill, *, agent: str, market_type: str, timeframe: str) -> bool:
    doc = skill.doc
    if doc.agents and agent not in doc.agents:
        return False
    if doc.applies_to.markets:
        allowed: set[str] = set()
        for m in doc.applies_to.markets:
            key = m.lower()
            allowed |= MARKET_ALIASES.get(key, frozenset({key}))
        if market_type.lower() not in allowed:
            return False
    return not (doc.applies_to.timeframes and timeframe.upper() not in doc.applies_to.timeframes)


def _render(chosen: list[tuple[ResolvedSkill, str, str]]) -> str:
    grouped: dict[str, tuple[ResolvedSkill, list[tuple[str, str]]]] = {}
    for skill, heading, body in chosen:
        grouped.setdefault(skill.ref.slug, (skill, []))[1].append((heading, body))
    out: list[str] = []
    for skill, items in grouped.values():
        out.append(f'<skill id="{skill.ref.slug}" version="{skill.ref.version}">')
        out.extend(f"### {heading}\n{body}" for heading, body in items)
        out.append("</skill>")
    return "\n".join(out)


def select_sections(
    skills: list[ResolvedSkill],
    *,
    agent: str,
    market_type: str,
    timeframe: str,
    max_chars: int = 8000,
) -> SkillContext:
    wanted = AGENT_SECTIONS.get(agent, AGENT_SECTIONS["judge"])
    chosen: list[tuple[ResolvedSkill, str, str]] = []
    for skill in skills:
        if not applies(skill, agent=agent, market_type=market_type, timeframe=timeframe):
            continue
        for heading in wanted:
            body = skill.doc.sections.get(heading)
            if body:
                chosen.append((skill, heading, body))
    dropped: list[tuple[str, str]] = []
    for heading in DROP_ORDER:
        if len(_render(chosen)) <= max_chars:
            break
        keep = [c for c in chosen if c[1] != heading]
        dropped += [(c[0].ref.slug, c[1]) for c in chosen if c[1] == heading]
        chosen = keep
    refs = tuple(sorted({c[0].ref for c in chosen}, key=lambda r: r.slug))
    return SkillContext(
        _render(chosen), refs, tuple((c[0].ref.slug, c[1]) for c in chosen), tuple(dropped)
    )
