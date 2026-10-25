"""JSON extraction with salvage (FR-M3-03). LLMs wrap JSON in prose and code fences, leave trailing commas, use smart
quotes or get cut off at the token limit. We recover what is unambiguous and refuse the rest - never guess a value."""

from __future__ import annotations

import ast
import json
import re
from typing import Any

from app.llm.errors import LLMOutputInvalid

_FENCE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.DOTALL)
_TRAILING_COMMA = re.compile(r",\s*([}\]])")
_SMART = str.maketrans({"“": '"', "”": '"', "‘": "'", "’": "'"})


def _first_balanced(text: str) -> tuple[str, bool] | None:
    """Return (candidate, complete) for the first top-level object/array, tracking strings. Truncated => closed by us."""
    start = next((i for i, c in enumerate(text) if c in "{["), None)
    if start is None:
        return None
    stack: list[str] = []
    in_str = False
    escaped = False
    for i in range(start, len(text)):
        c = text[i]
        if in_str:
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_str = False
            continue
        if c == '"':
            in_str = True
        elif c in "{[":
            stack.append("}" if c == "{" else "]")
        elif c in "}]":
            if not stack or stack.pop() != c:
                return text[start : i + 1], False
            if not stack:
                return text[start : i + 1], True
    tail = '"' if in_str else ""
    return text[start:] + tail + "".join(reversed(stack)), False


def _loads(candidate: str) -> Any:
    try:
        return json.loads(candidate)
    except ValueError:
        pass
    repaired = _TRAILING_COMMA.sub(r"\1", candidate.translate(_SMART))
    try:
        return json.loads(repaired)
    except ValueError:
        pass
    # python-literal style ('single quotes', True/None): literal_eval is safe (literals only, no code)
    literal = re.sub(
        r"\btrue\b", "True", re.sub(r"\bfalse\b", "False", re.sub(r"\bnull\b", "None", repaired))
    )
    try:
        return ast.literal_eval(literal)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        raise LLMOutputInvalid("the model did not return parseable JSON") from None


def extract_json(text: str) -> Any:
    """First JSON object/array in ``text`` (fenced or not). Raises ``LLMOutputInvalid`` when nothing usable exists."""
    if not text or not text.strip():
        raise LLMOutputInvalid("the model returned an empty answer")
    cleaned = text.lstrip("﻿")
    fenced = _FENCE.search(cleaned)
    body = fenced.group(1) if fenced else cleaned
    found = _first_balanced(body) or (_first_balanced(cleaned) if fenced else None)
    if found is None:
        raise LLMOutputInvalid("the model answer contains no JSON object")
    value = _loads(found[0])
    if not isinstance(value, (dict, list)):
        raise LLMOutputInvalid("the model answer is not a JSON object")
    return value
