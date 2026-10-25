"""Remove secrets and account identifiers from text BEFORE it is sent to an LLM provider (FR-M3-10 / NFR security).

Defence in depth: prompts are built from verified data and sanitised news, none of which should contain credentials, but a
mistake here would leak them to a third party, so the last step before the network is a scrubber.
"""

from __future__ import annotations

import re

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}\b"), "[redacted-key]"),  # OpenAI / Anthropic style keys
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[redacted-key]"),  # AWS access key ids
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-]{16,}"), "Bearer [redacted-token]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|secret|token|password|passwd|access[_-]?token)\s*[:=]\s*\S+"
        ),
        r"\1=[redacted]",
    ),
    (
        re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\b"),
        "[redacted-jwt]",
    ),  # JWTs
    (re.compile(r"\b[A-Fa-f0-9]{40,}\b"), "[redacted-hex]"),  # long hex secrets / hashes of secrets
    (
        re.compile(r"\b[A-Za-z0-9+/]{40,}={0,2}(?![A-Za-z0-9+/=])"),
        "[redacted-blob]",
    ),  # long base64-ish blobs
    (re.compile(r"\b\d{9,18}\b"), "[redacted-number]"),  # account / client / login numbers
)


def redact(text: str) -> str:
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text
