"""Judge (FR-M3-05/06/07/12): skeptical, deep tier, direction-locked, advisory-only levels, graceful fallback.

* The trigger's direction is FIXED. If the model wants the other way, the verdict becomes ``take=False`` (disagreement is
  expressed as a refusal, never a reversal).
* Price levels the model returns are ADVISORY: stored in ``Verdict.advisory_levels`` only, and dropped when implausible
  (outside the snapshot's recent range plus a volatility margin). There is no path from model text to an order parameter.
* If the judge cannot answer, the verdict is ``unavailable``; the strategy's fallback decides: ``skip`` (default) never
  trades, ``rules_only`` passes the rules signal through flagged ``ai_reviewed=False`` for the risk engine's own gates.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from app.agents.context import AgentView
from app.agents.prompts import PromptRegistry
from app.agents.runner import run_structured
from app.agents.schemas import JudgeOut
from app.core.enums import Side
from app.core.interfaces import LLMProvider
from app.core.logging import get_logger
from app.core.models import AdvisoryLevels, MarketSnapshot, TriggerEvent, Verdict
from app.core.models.ops import LLMRequest
from app.llm.errors import LLMError

log = get_logger(__name__)
Fallback = Literal["skip", "rules_only"]
LEVEL_MARGIN_ATRS = Decimal(3)


class JudgeContradictionError(ValueError):
    """take=true without a direction while the trigger has none: an unusable answer, retried like bad JSON."""


@dataclass(frozen=True)
class JudgeResult:
    verdict: Verdict
    prompt_version: str | None = None
    model_id: str | None = None
    attempts: int = 0
    notes: tuple[str, ...] = field(default_factory=tuple)
    fallback_used: bool = False
    error: str | None = None


def levels_plausible(
    levels: AdvisoryLevels, snapshot: MarketSnapshot
) -> tuple[AdvisoryLevels | None, list[str]]:
    """Keep only levels inside [lowest low - 3 ATR, highest high + 3 ATR] of the snapshot's candles."""
    if not snapshot.candles:
        return None, ["advisory levels dropped: no candles to check them against"]
    low = min(c.low for c in snapshot.candles)
    high = max(c.high for c in snapshot.candles)
    atr = snapshot.indicator("atr14") or Decimal(0)
    lo, hi = low - LEVEL_MARGIN_ATRS * atr, high + LEVEL_MARGIN_ATRS * atr
    kept: dict[str, Decimal | None] = {}
    notes: list[str] = []
    for name in ("entry", "stop", "target"):
        value = getattr(levels, name)
        if value is not None and not (lo <= value <= hi):
            notes.append(f"advisory {name} {value} dropped: outside the observed range {lo}..{hi}")
            value = None
        kept[name] = value
    if all(v is None for v in kept.values()):
        return None, notes
    return AdvisoryLevels(**kept), notes


def unavailable_verdict(event: TriggerEvent, reason: str, fallback: Fallback) -> Verdict:
    """FR-M3-12. ``skip`` never trades; ``rules_only`` forwards the rules signal, flagged as not AI-reviewed."""
    if fallback == "rules_only" and event.direction is not None:
        return Verdict(
            take=True, direction=event.direction, confidence=0, status="unavailable", ai_reviewed=False,
            thesis=f"AI review unavailable ({reason}); the rules signal is forwarded unreviewed (rules_only fallback).",
            risk_notes="not reviewed by the AI judge; the risk engine's rules-only gates apply",
        )  # fmt: skip
    return Verdict(
        take=False, direction=event.direction, confidence=0, status="unavailable", ai_reviewed=False,
        thesis=f"AI review unavailable ({reason}); the signal is skipped (skip fallback).",
    )  # fmt: skip


class Judge:
    def __init__(
        self,
        llm: LLMProvider,
        prompts: PromptRegistry,
        *,
        fallback: Fallback = "skip",
        max_retries: int = 2,
        max_tokens: int = 4096,
    ) -> None:
        self._llm, self._prompts, self._fallback = llm, prompts, fallback
        self._retries, self._max_tokens = max_retries, max_tokens

    async def decide(
        self, view: AgentView, event: TriggerEvent, snapshot: MarketSnapshot
    ) -> JudgeResult:
        template = self._prompts.get("judge")
        rendered = self._prompts.render("judge", **view.parts)
        request = LLMRequest(
            tier=template.tier, system=rendered.system, prompt=rendered.user, max_tokens=self._max_tokens,
            json_schema_name="verdict", json_schema=JudgeOut.model_json_schema(), prompt_version=rendered.version, agent="judge",
        )  # fmt: skip

        def validate(data: object) -> JudgeOut:
            out = JudgeOut.model_validate(data)
            if out.take and event.direction is None and out.direction is None:
                raise JudgeContradictionError(
                    "take=true needs a direction (buy or sell) because the trigger has none"
                )
            return out

        try:
            result = await run_structured(self._llm, request, validate, max_retries=self._retries)
        except LLMError as exc:
            log.warning("judge_unavailable", error=exc.code, fallback=self._fallback)
            return JudgeResult(
                unavailable_verdict(event, exc.code, self._fallback),
                rendered.version,
                None,
                0,
                (),
                True,
                exc.code,
            )
        out: JudgeOut = result.value
        notes: list[str] = []
        take = out.take
        thesis = out.thesis
        model_dir = Side(out.direction) if out.direction else None
        if event.direction is not None:
            direction: Side | None = event.direction
            if take and model_dir is not None and model_dir is not event.direction:
                take = False
                thesis = f"The judge disagreed with the trigger direction ({model_dir.value} vs {event.direction.value}); no trade. {out.thesis}"
                notes.append("direction_disagreement")
        else:
            direction = model_dir
        levels = out.advisory_levels.to_core() if out.advisory_levels else None
        if levels is not None:
            levels, level_notes = levels_plausible(levels, snapshot)
            notes += level_notes
        verdict = out.to_verdict(
            direction=direction, take=take, thesis=thesis[:2000], levels=levels
        )
        if notes:
            verdict = verdict.model_copy(
                update={
                    "risk_notes": (verdict.risk_notes + " | " + "; ".join(notes))[:1000].lstrip(
                        " |"
                    )
                }
            )
        return JudgeResult(
            verdict, rendered.version, result.response.model_id, result.attempts, tuple(notes)
        )


def rules_only_verdict(event: TriggerEvent, reason: str) -> Verdict:
    """The deliberate no-AI path (rules_only mode or a budget bypass): the rules signal, flagged ``ai_reviewed=False``."""
    if event.direction is None:
        return Verdict(
            take=False, confidence=0, ai_reviewed=False,
            thesis=f"rules-only ({reason}): the trigger carries no direction, so there is nothing to forward.",
        )  # fmt: skip
    return Verdict(
        take=True, direction=event.direction, confidence=0, ai_reviewed=False,
        thesis=f"rules-only ({reason}): the rules signal is forwarded without AI review.",
        risk_notes="not reviewed by the AI judge; the risk engine's rules-only gates apply",
    )  # fmt: skip
