from decimal import Decimal

import pytest

from app.data.sentiment import FinbertScorer, LexiconScorer


def _pipe(rows):
    return lambda texts: [rows[t] for t in texts]


def _row(pos: str, neg: str, neu: str = "0"):
    return [{"label": "positive", "score": pos}, {"label": "negative", "score": neg}, {"label": "neutral", "score": neu}]


@pytest.mark.asyncio
async def test_score_is_positive_minus_negative_quantised():
    scorer = FinbertScorer(pipeline=_pipe({"up": _row("0.7", "0.1", "0.2"), "down": _row("0.05", "0.9", "0.05")}))
    assert await scorer.score_many(["up", "down"]) == [Decimal("0.600"), Decimal("-0.850")]
    assert await scorer.score_many([]) == []


@pytest.mark.asyncio
async def test_inference_failure_falls_back_to_the_lexicon():
    def boom(_texts):
        raise RuntimeError("model unavailable")

    text = "Gold surges on strong demand"
    got = await FinbertScorer(pipeline=boom).score_many([text])
    assert got == await LexiconScorer().score_many([text])
