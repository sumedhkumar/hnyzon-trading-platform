"""Opt-in live check: the whole decision pipeline against the real DeepSeek API.

Skipped unless ``HNYZON_DEEPSEEK_API_KEY`` is in the environment (it costs a few cents):
    HNYZON_DEEPSEEK_API_KEY=... uv run pytest backend/tests/test_live_deepseek.py -s
"""

from __future__ import annotations

import os

import pytest

from app.core.clock import FakeClock
from app.core.config import load_settings
from app.llm.factory import build_llm
from app.platform.db import models as m
from app.platform.db.session import Database
from tests.pipe_rig import NOW, PipeRig

pytestmark = pytest.mark.skipif(
    not os.environ.get("HNYZON_DEEPSEEK_API_KEY"), reason="no live DeepSeek key in the environment"
)


class _NoVault:
    async def get_secret(self, name: str) -> str:
        raise KeyError(name)


async def test_pipeline_runs_end_to_end_on_deepseek(sqlite_db: Database, clock: FakeClock) -> None:
    clock.set(NOW)
    settings = load_settings(
        llm_provider="deepseek", llm_model_fast="deepseek-chat", llm_model_deep="deepseek-chat"
    )
    rig = await PipeRig(sqlite_db, clock, llm=build_llm(settings, _NoVault())).setup()  # type: ignore[arg-type]
    event = await rig.event()
    result = await rig.pipeline.process(event, rig.ctx())
    print("pipeline result:", result.status, result.reason)
    decision = await rig.decision(event.id)
    print("decision:", decision.take, decision.confidence, decision.ai_reviewed, decision.block_reason)
    print("trace:", *decision.verdict.get("trace", []), sep="\n  ")
    reports = await rig.rows(m.AgentReportRow)
    assert sorted(r.agent for r in reports) == ["chart", "macro", "sentiment", "technical"]
    assert decision.ai_reviewed is True and decision.model_id.startswith("deepseek")
    usage = await rig.rows(m.LlmUsage)
    assert len(usage) == 5 and all(u.output_tokens > 0 for u in usage)
