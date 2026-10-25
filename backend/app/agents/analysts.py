"""Analysts (FR-M3-02): Technical, Sentiment/News, Chart/Structure (vision), Macro/Fundamental.

Each analyst sees only its own context view, returns a schema-validated ``AgentReport`` with provenance-tagged claims, and
NEVER raises: a failure becomes a report with ``failed=True`` so one broken analyst yields a partial run. If every analyst
fails the run aborts with ``AllAnalystsFailedError`` and a clear reason (the judge is not asked to guess from nothing).

Claims tagged ``live`` are checked against the context: any number the model cites as live that does not appear in the
data it was given is downgraded to ``model_reasoning`` (the model is not allowed to launder an invention as a measurement).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from app.agents.context import AgentView
from app.agents.prompts import PromptRegistry
from app.agents.runner import run_structured
from app.agents.schemas import AnalystOut
from app.core.enums import Provenance
from app.core.errors import HnyzonError
from app.core.interfaces import LLMProvider
from app.core.logging import get_logger
from app.core.models import AgentReport, Claim
from app.core.models.ops import LLMRequest
from app.llm.errors import LLMError

log = get_logger(__name__)
LlmFor = Callable[[str], LLMProvider]
_NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?![\w])")
DEFAULT_ROSTER = ("technical", "sentiment", "chart", "macro")
PROMPTS = {
    "technical": "analyst_technical",
    "sentiment": "analyst_sentiment",
    "chart": "analyst_chart",
    "macro": "analyst_macro",
}


class AllAnalystsFailedError(HnyzonError):
    code = "all_analysts_failed"


@dataclass(frozen=True)
class AnalystResult:
    agent: str
    report: AgentReport
    attempts: int = 0
    downgraded_claims: int = 0


def _significant(number: str) -> bool:
    """Only numbers that look like data (decimals or 3+ digits); '14' in 'RSI 14' or '2' in 'two' are not checked."""
    return "." in number or len(number) >= 3


def verify_live_claims(claims: Sequence[Claim], context_text: str) -> tuple[tuple[Claim, ...], int]:
    available = set(_NUMBER.findall(context_text.replace(",", "")))
    out: list[Claim] = []
    downgraded = 0
    for claim in claims:
        if claim.provenance is Provenance.LIVE:
            cited = [n for n in _NUMBER.findall(claim.text.replace(",", "")) if _significant(n)]
            if any(n not in available for n in cited):
                claim = Claim(text=claim.text, provenance=Provenance.MODEL_REASONING)
                downgraded += 1
        out.append(claim)
    return tuple(out), downgraded


class Analyst:
    def __init__(
        self,
        name: str,
        llm_for: LlmFor,
        prompts: PromptRegistry,
        *,
        max_retries: int = 2,
        max_tokens: int = 2048,
    ) -> None:
        if name not in PROMPTS:
            raise ValueError(f"unknown analyst {name!r}")
        self.name, self._llm_for, self._prompts = name, llm_for, prompts
        self._retries, self._max_tokens = max_retries, max_tokens

    async def run(self, view: AgentView, *, image_refs: tuple[str, ...] = ()) -> AnalystResult:
        template_name = PROMPTS[self.name]
        template = self._prompts.get(template_name)
        try:
            rendered = self._prompts.render(template_name, **view.parts)
            request = LLMRequest(
                tier=template.tier, system=rendered.system, prompt=rendered.user, max_tokens=self._max_tokens,
                json_schema_name="analyst_report", json_schema=AnalystOut.model_json_schema(),
                image_refs=image_refs if self.name == "chart" else (), prompt_version=rendered.version, agent=self.name,
            )  # fmt: skip
            result = await run_structured(
                self._llm_for(self.name),
                request,
                AnalystOut.model_validate,
                max_retries=self._retries,
            )
        except LLMError as exc:
            log.warning("analyst_failed", agent=self.name, error=exc.code)
            return AnalystResult(
                self.name,
                AgentReport(
                    agent=self.name,
                    headline="analyst unavailable",
                    failed=True,
                    error=exc.code,
                    prompt_version=template.ref,
                ),
            )
        except (
            HnyzonError
        ) as exc:  # prompt/context problems are bugs, but they must not take the run down
            log.error("analyst_misconfigured", agent=self.name, error=exc.code)
            return AnalystResult(
                self.name,
                AgentReport(
                    agent=self.name,
                    headline="analyst unavailable",
                    failed=True,
                    error=exc.code,
                    prompt_version=template.ref,
                ),
            )
        out: AnalystOut = result.value
        context_text = "\n".join(view.parts.values())
        base = tuple(Claim(text=c.text, provenance=Provenance(c.provenance)) for c in out.claims)
        claims, downgraded = verify_live_claims(base, context_text)
        report = out.to_report(
            self.name,
            prompt_version=rendered.version,
            model_id=result.response.model_id,
            claims=claims,
        )
        return AnalystResult(self.name, report, result.attempts, downgraded)


async def run_analysts(
    analysts: Sequence[Analyst], views: dict[str, AgentView], *, image_refs: tuple[str, ...] = ()
) -> list[AnalystResult]:
    """Run in parallel. Partial failure is a result; total failure is an error."""
    if not analysts:
        raise AllAnalystsFailedError(
            "no analysts are configured for this strategy", missing_input="roster"
        )
    raw = await asyncio.gather(
        *(a.run(views[a.name], image_refs=image_refs) for a in analysts), return_exceptions=True
    )
    results: list[AnalystResult] = []
    for analyst, outcome in zip(analysts, raw, strict=True):
        if isinstance(outcome, AnalystResult):
            results.append(outcome)
            continue
        if not isinstance(outcome, Exception):  # cancellation etc. must propagate
            raise outcome
        log.error("analyst_crashed", agent=analyst.name, exc_type=type(outcome).__name__)
        crashed = AgentReport(
            agent=analyst.name,
            headline="analyst unavailable",
            failed=True,
            error=type(outcome).__name__,
        )
        results.append(AnalystResult(analyst.name, crashed))
    if all(r.report.failed for r in results):
        reasons = ", ".join(f"{r.agent}={r.report.error}" for r in results)
        raise AllAnalystsFailedError(f"every analyst failed ({reasons})", missing_input="analysts")
    return list(results)
