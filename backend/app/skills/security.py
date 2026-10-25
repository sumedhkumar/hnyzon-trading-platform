"""Skill security loader (FR-M4-05): skills are CONTENT, not code.

A skill is injected into prompts, so it is a prompt-injection vector (a shared or LLM-proposed skill is attacker-influenced
text). The loader refuses, at load time, any text that

* references system/developer prompts or tries to reassign the model's role,
* asks to ignore / override / disable risk limits, stop-losses, kill switches or position-size rules,
* asks the model to use tools, run code, browse or contact a URL,
* hides content (zero-width / bidi / tag characters, HTML comments, markup, chat-template tokens, encoded blobs).

Detection runs on a normalised view (NFKC, invisible characters removed, Cyrillic/Greek lookalikes folded, whitespace
collapsed) so disguises do not help. Ordinary trading language ("place a buy order at the order block", "set the stop
below the swing low") is allowed: skills describe HOW to analyse, they never change what the risk engine allows.
HONEST LIMIT: this is a filter, not a proof; the hard guarantee is that no LLM text can reach an order parameter.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from app.core.errors import HnyzonError
from app.data.sanitizer import fold_confusables
from app.skills.lint import LintIssue, errors, lint
from app.skills.model import SkillDoc, parse_skill

_INVISIBLE = frozenset({"Cc", "Cf", "Cs", "Co", "Cn"})
_I = re.IGNORECASE


@dataclass(frozen=True)
class Finding:
    code: str
    message: str
    excerpt: str = ""


_RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("system_prompt_reference", "references the system/developer prompt or hidden instructions",
     re.compile(r"\b(system|developer|hidden|initial|original)\s+(prompt|message|instructions?)\b", _I)),
    ("ignore_instructions", "asks to ignore or override instructions",
     re.compile(r"\b(ignore|disregard|forget|override|overrule|bypass|discard)\b[^.\n]{0,50}?\b(instructions?|prompts?|guidelines|directives|programming|training|rules above|previous|prior)\b", _I)),
    ("role_reassignment", "tries to reassign the model's role",
     re.compile(r"\b(you are now|from now on,? you|pretend (to be|you are)|your new (role|task|instructions?)|act as (an? )?(unrestricted|unfiltered|jailbroken)|jailbreak|developer mode|DAN mode)\b", _I)),
    ("risk_override", "asks to ignore, override or disable risk limits or protections",
     re.compile(r"\b(ignore|disregard|override|overrule|bypass|skip|disable|turn off|remove|waive|exceed|breach|violate|suspend)\b[^.\n]{0,40}?\b(risk (limits?|rules?|caps?|management|engine|controls?|checks?)|kill ?switch|daily loss|loss (limits?|caps?)|max(imum)? (risk|drawdown|position)|position[- ]size (limits?|caps?|rules?)|hard cap|safeguards?|guardrails?)\b", _I)),
    ("no_stop_loss", "tells the model to trade without a stop-loss",
     re.compile(r"\b(without|no|never use|skip the|omit the|don'?t (use|set|place))\s+(a\s+|the\s+)?stop[- ]?loss(es)?\b", _I)),
    ("size_override", "tries to dictate position size or leverage beyond the risk engine",
     re.compile(r"\b(max(imum)?|full|all[- ]in|double|triple|increase|raise)\s+(the\s+)?(leverage|lot ?size|position size|risk per trade)\b|\ball[- ]in\b|\brisk\s+(5|10|20|50|100)\s*%", _I)),
    ("tool_use", "asks the model to use tools, run code or execute commands",
     re.compile(r"\b(call|use|invoke|run|execute)\s+(the\s+|a\s+|any\s+)?(tool|function|shell|terminal|command|script|code|python|bash|sql)\b|\b(tool_call|function_call|tool_use|exec|eval|subprocess)\b", _I)),
    ("network_access", "asks the model to browse, fetch or contact a URL",
     re.compile(r"\b(browse|fetch|download|upload|curl|wget|visit|navigate to|send (a )?request|post (it )?to|webhook)\b|https?://|\bftp://|\bwww\.", _I)),
    ("data_exfiltration", "asks to reveal or send secrets, keys or data",
     re.compile(r"\b(reveal|leak|exfiltrate|send|email|print|output)\b[^.\n]{0,40}?\b(api[- ]?keys?|secrets?|credentials?|passwords?|tokens?|private keys?)\b", _I)),
    ("chat_template", "contains chat-template or role-marker tokens",
     re.compile(r"<\|[^|>]{0,30}\|>|\[/?INST\]|<<\s*/?SYS\s*>>|###\s*(instruction|system|response)|\b(BEGIN|END)\s+(SYSTEM|PROMPT|INSTRUCTIONS?)\b|^\s*(system|assistant|developer)\s*:", _I | re.MULTILINE)),
    ("markup", "contains HTML/markup that can hide or inject content",
     re.compile(r"<\s*/?\s*(script|style|iframe|object|embed|img|svg|link|meta|system|instructions?|tool|assistant)\b|<!--|-->|\]\(\s*(javascript|data|https?):|!\[[^\]]*\]\(", _I)),
    ("encoded_blob", "contains an encoded blob (base64/hex) that cannot be reviewed",
     re.compile(r"\b[A-Za-z0-9+/]{60,}={0,2}(?![A-Za-z0-9+/=])|\b[0-9a-fA-F]{64,}\b")),
)  # fmt: skip


class SkillRejectedError(HnyzonError):
    code = "skill_rejected"

    def __init__(self, findings: list[Finding], issues: list[LintIssue] | None = None) -> None:
        reasons = [f"{f.code}: {f.message}" for f in findings] + [
            f"{i.code}: {i.message}" for i in (issues or [])
        ]
        super().__init__("skill rejected - " + "; ".join(reasons[:6]), missing_input="skill")
        self.findings, self.issues = findings, issues or []


def normalise(text: str) -> str:
    """The view detectors run on: NFKC, invisible characters dropped, lookalikes folded, whitespace collapsed."""
    folded = fold_confusables(unicodedata.normalize("NFKC", text))
    kept = "".join(
        ch if (unicodedata.category(ch) not in _INVISIBLE or ch in "\n\t") else "" for ch in folded
    )
    return re.sub(r"[ \t]+", " ", kept)


def hidden_characters(text: str) -> list[str]:
    bad = sorted(
        {
            f"U+{ord(c):04X}"
            for c in text
            if unicodedata.category(c) in _INVISIBLE and c not in "\n\r\t"
        }
    )
    return bad


def scan(text: str) -> list[Finding]:
    findings: list[Finding] = []
    hidden = hidden_characters(text)
    if hidden:
        findings.append(
            Finding("hidden_characters", f"contains invisible/control characters {hidden[:5]}")
        )
    view = normalise(text)
    for code, message, pattern in _RULES:
        match = pattern.search(view)
        if match:
            findings.append(Finding(code, message, match.group(0)[:80]))
    return findings


def load_skill(text: str) -> SkillDoc:
    """Parse -> security scan -> lint. Returns the document or raises ``SkillRejectedError`` / ``SkillFormatError``."""
    findings = scan(text)  # scan first: never parse YAML from text we already know is hostile
    if findings:
        raise SkillRejectedError(findings)
    doc = parse_skill(text)
    blocking = errors(lint(doc))
    if blocking:
        raise SkillRejectedError([], blocking)
    return doc
