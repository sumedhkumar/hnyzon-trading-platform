"""Deterministic offline LLM (FR-M3-01): scripted responses, failure injection, and record/replay cassettes.

Used by every offline test, the evaluation harness in CI and the default ``llm_provider=fake`` dev mode. It never
touches the network. Token counts are a fixed function of the text (4 chars ~ 1 token) so cost reports are stable; model
ids default to ``fake-fast`` / ``fake-deep`` which are *unpriced* on purpose (exercises the "unpriced, not zero" rule).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Literal

from app.core.interfaces import LLMProvider
from app.core.models.ops import LLMRequest, LLMResponse
from app.llm.errors import LLMError

Script = str | Sequence[str] | Callable[[LLMRequest], str]
NO_OPINION = (
    '{"take": false, "confidence": 0, "thesis": "fake provider: no opinion", "invalidation": "", '
    '"risk_notes": "offline fake LLM", "evidence": []}'
)
NEUTRAL_REPORT = '{"headline": "fake provider: no view", "claims": []}'


def _tokens(text: str) -> int:
    return max(1, len(text) // 4)


def request_key(request: LLMRequest) -> str:
    material = json.dumps(
        [request.tier, request.system, request.prompt, request.json_schema_name, list(request.image_refs)],
        ensure_ascii=False, sort_keys=True,
    )  # fmt: skip
    return hashlib.sha256(material.encode()).hexdigest()


class FakeLLM:
    name = "fake-llm"

    def __init__(
        self,
        script: Script | Mapping[str, Script] | None = None,
        *,
        model_fast: str = "fake-fast",
        model_deep: str = "fake-deep",
        cassette: Path | None = None,
        mode: Literal["script", "record", "replay"] = "script",
        inner: LLMProvider | None = None,
    ) -> None:
        self._script = script
        self._models = {"fast": model_fast, "deep": model_deep}
        self._cursor: dict[str, int] = {}
        self.requests: list[LLMRequest] = []
        self.fail: dict[str, Exception] = {}  # agent -> error raised on EVERY call until removed
        self.fail_next: list[Exception] = []  # raised once each, in order, whatever the agent
        self.hang: set[str] = set()  # agents whose calls never return (timeout tests)
        self._cassette, self._mode, self._inner = cassette, mode, inner
        self._tape: dict[str, dict[str, object]] = {}
        if cassette is not None and cassette.exists():
            self._tape = json.loads(cassette.read_text(encoding="utf-8"))
        if mode == "record" and inner is None:
            raise ValueError("record mode needs an inner provider")

    # ---- scripting ------------------------------------------------------------------------------
    def _text_for(self, request: LLMRequest) -> str:
        agent = request.agent or "default"
        script: Script | None
        if isinstance(self._script, Mapping):
            script = self._script.get(agent, self._script.get("default"))
        else:
            script = self._script
        if script is None:
            return NO_OPINION if agent == "judge" else NEUTRAL_REPORT
        if callable(script):
            return script(request)
        if isinstance(script, str):
            return script
        i = self._cursor.get(agent, 0)
        self._cursor[agent] = i + 1
        return script[min(i, len(script) - 1)]

    def _response(self, request: LLMRequest, text: str) -> LLMResponse:
        return LLMResponse(
            text=text, model_id=self._models[request.tier],
            input_tokens=_tokens(request.system) + _tokens(request.prompt), output_tokens=_tokens(text),
            stop_reason="end_turn",
        )  # fmt: skip

    # ---- provider -------------------------------------------------------------------------------
    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        agent = request.agent or "default"
        if agent in self.hang:
            await asyncio.Event().wait()
        if self.fail_next:
            raise self.fail_next.pop(0)
        if agent in self.fail:
            raise self.fail[agent]
        key = request_key(request)
        if self._mode == "replay":
            entry = self._tape.get(key)
            if entry is None:
                raise LLMError("no cassette entry for this request (re-record with mode='record')")
            return LLMResponse.model_validate(entry)
        if self._mode == "record":
            assert self._inner is not None and self._cassette is not None
            response = await self._inner.complete(request)
            self._tape[key] = response.model_dump(mode="json")
            self._cassette.parent.mkdir(parents=True, exist_ok=True)
            self._cassette.write_text(
                json.dumps(self._tape, indent=2, sort_keys=True), encoding="utf-8"
            )
            return response
        return self._response(request, self._text_for(request))
