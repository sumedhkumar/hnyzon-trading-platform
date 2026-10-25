"""Headline sentiment (FR-M1-06): negation-aware lexicon first, SLM behind a Protocol hook.

Scores are in [-1, 1], quantised to 3 decimals. They are computed on SANITISED text, so injected
phrases cannot steer the number. Known limit: the lexicon is instrument-agnostic.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import yaml

DEFAULT_LEXICON = Path(__file__).parent / "data" / "lexicon.yaml"
_Q = Decimal("0.001")
_TOKEN = re.compile(r"[a-z][a-z'-]*")
_NEGATION_WINDOW = 3


@runtime_checkable
class SentimentScorer(Protocol):
    """Async so a small-language-model scorer can be dropped in without changing callers."""

    name: str

    async def score_many(self, texts: Sequence[str]) -> list[Decimal]: ...


class LexiconScorer:
    name = "lexicon"

    def __init__(self, path: Path = DEFAULT_LEXICON) -> None:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        self._weights: dict[str, Decimal] = {
            **{w: Decimal(str(v)) for w, v in data["positive"].items()},
            **{w: -Decimal(str(v)) for w, v in data["negative"].items()},
        }
        self._negators = frozenset(data["negators"])
        self._boost = {w: Decimal(str(v)) for w, v in data["intensifiers"].items()}

    def score(self, text: str) -> Decimal:
        tokens = _TOKEN.findall(text.lower())
        total = Decimal(0)
        magnitude = Decimal(0)
        for i, tok in enumerate(tokens):
            weight = self._weights.get(tok)
            if weight is None:
                continue
            window = tokens[max(0, i - _NEGATION_WINDOW) : i]
            if any(t in self._negators or t.endswith("n't") for t in window):
                weight = -weight * Decimal("0.8")
            for t in window[-1:]:
                weight *= self._boost.get(t, Decimal(1))
            total += weight
            magnitude += abs(weight)
        if magnitude == 0:
            return Decimal(0).quantize(_Q)
        return (total / (magnitude + 1)).quantize(_Q, rounding=ROUND_HALF_EVEN)

    async def score_many(self, texts: Sequence[str]) -> list[Decimal]:
        return [self.score(t) for t in texts]


class FinbertScorer:
    """FinBERT (ProsusAI/finbert) run locally: free, no key, no text leaves the machine.

    Score = P(positive) - P(negative), quantised like the lexicon scorer. ``transformers`` + ``torch`` are the optional
    ``ml`` extra and the model (~440 MB) downloads on first use, so both are imported/loaded lazily. If either is missing
    or inference fails, scoring falls back to ``fallback`` (the lexicon) rather than blocking a decision.
    """

    name = "finbert"

    def __init__(
        self,
        *,
        model: str = "ProsusAI/finbert",
        pipeline: Any | None = None,
        fallback: SentimentScorer | None = None,
    ) -> None:
        self._model, self._pipe, self._fallback = model, pipeline, fallback or LexiconScorer()
        self._lock = asyncio.Lock()

    def _load(self) -> Any:
        if self._pipe is None:
            from transformers import pipeline  # type: ignore[import-not-found,unused-ignore]

            self._pipe = pipeline(
                "text-classification",
                model=self._model,
                top_k=None,
                truncation=True,
                max_length=128,
            )
        return self._pipe

    def _run(self, texts: Sequence[str]) -> list[Decimal]:
        out: list[Decimal] = []
        for row in self._load()(list(texts)):
            p = {r["label"].lower(): Decimal(str(r["score"])) for r in row}
            out.append(
                (p.get("positive", Decimal(0)) - p.get("negative", Decimal(0))).quantize(
                    _Q, ROUND_HALF_EVEN
                )
            )
        return out

    async def score_many(self, texts: Sequence[str]) -> list[Decimal]:
        if not texts:
            return []
        try:
            async with (
                self._lock
            ):  # one model instance; inference is blocking, so off the event loop
                return await asyncio.to_thread(self._run, texts)
        except (
            Exception
        ):  # missing extra, no network for the first download, OOM: degrade, never block
            return await self._fallback.score_many(texts)


def aggregate(scores: Sequence[Decimal]) -> Decimal | None:
    """Mean score, None when there is nothing to average (never a fabricated 0)."""
    if not scores:
        return None
    return (sum(scores, Decimal(0)) / len(scores)).quantize(_Q, rounding=ROUND_HALF_EVEN)
