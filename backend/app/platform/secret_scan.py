"""Secret scanning (PRD section 11: "secrets scanning in CI"; section 6: "no secrets in logs or prompts").

Two uses, one engine:

* ``scan_text`` / ``scan_tree`` look for the *shape* of credentials (cloud keys, API keys, private keys, JWTs, bot tokens, assignments of
  long literals to names such as ``password``) in source files - the CI gate (``scripts/scan_secrets.py``).
* ``find_values`` looks for *known* secret values inside any blob (a log capture, an API response, an LLM prompt, a raw database dump) -
  the leak tests plant sentinel secrets, run the system, and assert none of them appears anywhere.

A line can opt out with ``# secret-scan: allow`` on it, or ``# secret-scan: allow-next`` on the line above (test fixtures that are
deliberately fake).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

ALLOW_MARK = "secret-scan: allow"
ALLOW_NEXT = "secret-scan: allow-next"
SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "dist",
        ".venv",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        "playwright-report",
        "test-results",
        "coverage",
        "screens",
    }
)
SKIP_SUFFIXES = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".ico",
        ".svg",
        ".woff",
        ".woff2",
        ".gz",
        ".zip",
        ".db",
        ".sqlite",
        ".lock",
        ".pyc",
        ".pdf",
    }
)
MAX_BYTES = 1_000_000

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("anthropic-key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}")),
    ("openai-style-key", re.compile(r"\bsk-[A-Za-z0-9]{32,}\b")),
    ("aws-access-key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    (
        "private-key",
        re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY(?: BLOCK)?-----"),
    ),
    ("github-token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{36,}\b")),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("telegram-bot-token", re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")),
    ("stripe-live-key", re.compile(r"\b(?:sk|rk)_live_[A-Za-z0-9]{16,}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    (
        "assigned-secret",
        re.compile(
            r"""(?ix)\b(?:api[_-]?key|secret(?:[_-]?key)?|access[_-]?token|auth[_-]?token|password|passwd)\b\s*[:=]\s*["']([^"'\s]{16,})["']"""
        ),
    ),
)
_PLACEHOLDER = re.compile(
    r"(?i)(change.?me|example|placeholder|dummy|your[_-]|<.+>|\$\{|xxxx|\*{4}|test|fake|sample|not-a-real|redacted|secret-scan)"
)


@dataclass(frozen=True)
class Finding:
    kind: str
    path: str
    line: int
    excerpt: str  # always masked


def _mask(text: str) -> str:
    return text if len(text) <= 8 else f"{text[:4]}...{text[-2:]} ({len(text)} chars)"


def scan_text(text: str, path: str = "<text>") -> list[Finding]:
    findings: list[Finding] = []
    previous = ""
    for number, line in enumerate(text.splitlines(), 1):
        allowed = ALLOW_MARK in line or ALLOW_NEXT in previous
        previous = line
        if allowed:
            continue
        for kind, pattern in _PATTERNS:
            match = pattern.search(line)
            if match is None:
                continue
            value = match.group(1) if match.groups() else match.group(0)
            if kind == "assigned-secret" and _PLACEHOLDER.search(value):
                continue
            findings.append(Finding(kind, path, number, _mask(value)))
    return findings


def iter_files(root: Path) -> Iterator[Path]:
    for path in sorted(root.rglob("*")):
        if any(part in SKIP_DIRS for part in path.parts) or not path.is_file():
            continue
        if path.suffix.lower() in SKIP_SUFFIXES or path.stat().st_size > MAX_BYTES:
            continue
        yield path


def scan_tree(root: Path) -> list[Finding]:
    findings: list[Finding] = []
    for path in iter_files(root):
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        findings.extend(scan_text(text, str(path.relative_to(root)).replace("\\", "/")))
    return findings


def find_values(haystack: str | bytes, secrets: Iterable[str]) -> list[str]:
    """Which of the known secret values occur in the blob? Returns masked excerpts of the leaked ones (empty = clean)."""
    text = haystack.decode("utf-8", "replace") if isinstance(haystack, bytes) else haystack
    return [_mask(secret) for secret in secrets if secret and secret in text]
