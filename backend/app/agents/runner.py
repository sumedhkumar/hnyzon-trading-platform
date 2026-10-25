"""Structured LLM call: extract JSON, validate against a schema, retry with the validation error (FR-M3-03, max 2 retries).

Transport-level retries (timeouts, 5xx, rate limits) belong to ``ResilientLLM``. This loop handles only *content* failures:
the model answered, but not with usable JSON. Each retry shows the model its own validation error, so it can fix the shape.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from app.agents.jsonutil import extract_json
from app.core.interfaces import LLMProvider
from app.core.models.ops import LLMRequest, LLMResponse
from app.llm.errors import LLMOutputInvalid


@dataclass(frozen=True)
class StructuredResult[T]:
    value: T
    response: LLMResponse
    attempts: int


def _short(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        parts = [
            f"{'.'.join(str(p) for p in e['loc']) or 'root'}: {e['msg']}" for e in exc.errors()[:4]
        ]
        return "; ".join(parts)[:300]
    return str(exc)[:300]


async def run_structured[T](
    llm: LLMProvider, request: LLMRequest, validate: Callable[[Any], T], *, max_retries: int = 2
) -> StructuredResult[T]:
    prompt = request.prompt
    last = "no answer"
    for attempt in range(1, max_retries + 2):
        response = await llm.complete(request.model_copy(update={"prompt": prompt}))
        try:
            return StructuredResult(validate(extract_json(response.text)), response, attempt)
        except (LLMOutputInvalid, ValidationError, ValueError) as exc:
            last = _short(exc)
            prompt = (
                f"{request.prompt}\n\n[VALIDATION ERROR] Your previous answer was rejected: {last}. "
                "Reply again with ONLY the JSON object described in the instructions."
            )
    raise LLMOutputInvalid(
        f"the model did not return valid JSON after {max_retries + 1} attempts ({last})"
    )
