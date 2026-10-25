"""What the model is ASKED to return and how it is validated (FR-M3-03, FR-M3-05).

These are LLM-facing schemas: tolerant of extra keys and of numbers sent as strings, strict about types and sizes.
Conversion into the core ``AgentReport`` / ``Verdict`` happens only after validation. Price levels are ADVISORY and
land only in ``advisory_levels`` - there is no field through which model text can become an order parameter.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.enums import Provenance, Side
from app.core.models import AdvisoryLevels, AgentReport, Claim, Verdict


def _decimal_or_none(v: Any) -> Decimal | None:
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        raise ValueError("a price cannot be a boolean")
    try:
        d = Decimal(str(v).replace(",", ""))
    except InvalidOperation:
        raise ValueError(f"{v!r} is not a number") from None
    if not d.is_finite() or d <= 0:
        raise ValueError("a price level must be a positive finite number")
    return d


class LevelsOut(BaseModel):
    model_config = ConfigDict(extra="ignore")
    entry: Decimal | None = None
    stop: Decimal | None = None
    target: Decimal | None = None

    @field_validator("entry", "stop", "target", mode="before")
    @classmethod
    def _num(cls, v: Any) -> Decimal | None:
        return _decimal_or_none(v)

    def to_core(self) -> AdvisoryLevels | None:
        if self.entry is None and self.stop is None and self.target is None:
            return None
        return AdvisoryLevels(entry=self.entry, stop=self.stop, target=self.target)


class ClaimOut(BaseModel):
    model_config = ConfigDict(extra="ignore")
    text: str = Field(min_length=1, max_length=600)
    provenance: Literal["live", "model_reasoning"] = "model_reasoning"

    @field_validator("provenance", mode="before")
    @classmethod
    def _prov(cls, v: Any) -> Any:
        return (
            "model_reasoning"
            if v in (None, "")
            else str(v).strip().lower().replace(" ", "_").replace("-", "_")
        )


class AnalystOut(BaseModel):
    model_config = ConfigDict(extra="ignore")
    headline: str = Field(min_length=1, max_length=300)
    claims: list[ClaimOut] = Field(default_factory=list, max_length=12)
    bias: Literal["bullish", "bearish", "neutral"] | None = None
    event_risks: list[str] = Field(default_factory=list, max_length=8)
    advisory_levels: LevelsOut | None = None

    @field_validator("bias", mode="before")
    @classmethod
    def _bias(cls, v: Any) -> Any:
        return None if v in (None, "") else str(v).strip().lower()

    def to_report(
        self,
        agent: str,
        *,
        prompt_version: str,
        model_id: str,
        claims: tuple[Claim, ...] | None = None,
    ) -> AgentReport:
        built = (
            claims
            if claims is not None
            else tuple(Claim(text=c.text, provenance=Provenance(c.provenance)) for c in self.claims)
        )
        extra = tuple(
            Claim(text=f"event risk: {e[:300]}", provenance=Provenance.MODEL_REASONING)
            for e in self.event_risks
        )
        bias = (
            (Claim(text=f"bias: {self.bias}", provenance=Provenance.MODEL_REASONING),)
            if self.bias
            else ()
        )
        return AgentReport(
            agent=agent, headline=self.headline, claims=bias + built + extra,
            advisory_levels=self.advisory_levels.to_core() if self.advisory_levels else None,
            prompt_version=prompt_version, model_id=model_id,
        )  # fmt: skip


class JudgeOut(BaseModel):
    model_config = ConfigDict(extra="ignore")
    take: bool
    direction: Literal["buy", "sell"] | None = None
    confidence: int = Field(ge=0, le=100)
    thesis: str = Field(min_length=1, max_length=2000)
    invalidation: str = Field(default="", max_length=1000)
    risk_notes: str = Field(default="", max_length=1000)
    evidence: list[str] = Field(default_factory=list, max_length=12)
    advisory_levels: LevelsOut | None = None

    @field_validator("direction", mode="before")
    @classmethod
    def _dir(cls, v: Any) -> Any:
        if v in (None, "", "none", "None", "null"):
            return None
        text = str(v).strip().lower()
        return {"long": "buy", "short": "sell", "bullish": "buy", "bearish": "sell"}.get(text, text)

    @field_validator("confidence", mode="before")
    @classmethod
    def _conf(cls, v: Any) -> Any:
        if isinstance(v, float) and 0 <= v <= 1:
            return round(v * 100)  # 0.72 -> 72
        if isinstance(v, str):
            v = v.strip().rstrip("%")
            return int(float(v)) if v.replace(".", "", 1).isdigit() else v
        return round(v) if isinstance(v, float) else v

    def to_verdict(
        self,
        *,
        direction: Side | None,
        take: bool,
        thesis: str | None = None,
        levels: AdvisoryLevels | None,
    ) -> Verdict:
        return Verdict(
            take=take, direction=direction, confidence=self.confidence,
            thesis=thesis or self.thesis, invalidation=self.invalidation, risk_notes=self.risk_notes,
            evidence=tuple(e[:300] for e in self.evidence), advisory_levels=levels,
        )  # fmt: skip
