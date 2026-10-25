"""Trade memory recall (FR-M8-03/10): "what happened the last times the setup looked like this?"

Each decision stores a SUMMARY built only from enumerated features (``features.summary_text``) and a deterministic hashed
embedding of it. Recall embeds the current setup the same way and ranks stored trades by cosine similarity, with a boost
for the same instrument and strategy. Executed trades carry their real outcome; trades the AI declined carry the outcome
the rules-only baseline later had (``skipped_win`` / ``skipped_loss``), so the judge also learns from what it skipped.

Storage is the same on SQLite and Postgres (embedding as JSON, similarity in Python over the most recent candidates), which
is exact and fast up to tens of thousands of trades per tenant. The pgvector extension is already present in the Postgres
image: when volumes demand it, store the vector in a ``vector`` column and let SQL rank - the ``MemoryRecall`` interface
does not change. Recalled items are summaries with ids, never raw text.
"""

from __future__ import annotations

import hashlib
import math
import uuid
from collections.abc import Sequence
from decimal import Decimal
from itertools import pairwise

from sqlalchemy import select

from app.agents.context import RecalledTrade
from app.core.models import MarketSnapshot, TriggerEvent
from app.memory.features import regime_features, summary_text
from app.platform.db.models import BaselineResultRow, DecisionRow, OutcomeRow, TradeMemoryRow
from app.platform.db.session import Database

DIM = 128
CANDIDATES = 500
SAME_INSTRUMENT_BOOST = 0.15
SAME_STRATEGY_BOOST = 0.10


class HashingEmbedder:
    """Deterministic feature-hashing embedding of a short, structured summary (no model, no network)."""

    def __init__(self, dim: int = DIM) -> None:
        self._dim = dim

    def embed(self, text: str) -> list[float]:
        tokens = text.lower().replace("|", " ").split()
        grams = tokens + [f"{a}_{b}" for a, b in pairwise(tokens)]
        vec = [0.0] * self._dim
        for g in grams:
            h = hashlib.sha1(g.encode(), usedforsecurity=False).digest()
            idx = int.from_bytes(h[:4], "big") % self._dim
            vec[idx] += 1.0 if h[4] & 1 else -1.0
        norm = math.sqrt(sum(v * v for v in vec))
        return [v / norm for v in vec] if norm else vec


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=False))  # both unit vectors


class TradeMemory:
    """Implements ``MemoryRecall`` for the context builder."""

    def __init__(self, db: Database, embedder: HashingEmbedder | None = None) -> None:
        self._db, self._embedder = db, embedder or HashingEmbedder()

    @property
    def embedder(self) -> HashingEmbedder:
        return self._embedder

    async def recall(
        self, event: TriggerEvent, snapshot: MarketSnapshot, k: int
    ) -> Sequence[RecalledTrade]:
        if k <= 0:
            return ()
        query = self._embedder.embed(summary_text(regime_features(snapshot, event, profile="any")))
        async with self._db.session(event.tenant_id) as s:
            rows = (
                (
                    await s.execute(
                        select(TradeMemoryRow)
                        .where(TradeMemoryRow.outcome.is_not(None))
                        .order_by(TradeMemoryRow.created_at.desc())
                        .limit(CANDIDATES)
                    )
                )
                .scalars()
                .all()
            )
        scored = []
        for r in rows:
            score = cosine(query, r.embedding) + (
                SAME_INSTRUMENT_BOOST if r.instrument == event.instrument else 0.0
            )
            score += SAME_STRATEGY_BOOST if r.strategy_id == event.strategy_id else 0.0
            scored.append((score, r))
        scored.sort(key=lambda t: t[0], reverse=True)
        return [
            RecalledTrade(summary=f"{r.summary} [decision {str(r.decision_id)[:8]}]", outcome=r.outcome, r_multiple=r.r_multiple, similarity=round(sc, 3))
            for sc, r in scored[:k]
        ]  # fmt: skip


async def sync_outcomes(db: Database, tenant_id: uuid.UUID) -> int:
    """Attach outcomes to stored summaries (idempotent). Real outcomes first, then the baseline's verdict on skipped trades."""
    updated = 0
    async with db.session(tenant_id) as s:
        pending = (
            (await s.execute(select(TradeMemoryRow).where(TradeMemoryRow.outcome.is_(None))))
            .scalars()
            .all()
        )
        for row in pending:
            outcome = (
                await s.execute(select(OutcomeRow).where(OutcomeRow.decision_id == row.decision_id))
            ).scalar_one_or_none()
            if outcome is not None:
                row.outcome, row.r_multiple = outcome.result, outcome.r_multiple
                updated += 1
                continue
            decision = (
                await s.execute(select(DecisionRow).where(DecisionRow.id == row.decision_id))
            ).scalar_one()
            base = (
                await s.execute(
                    select(BaselineResultRow).where(
                        BaselineResultRow.decision_id == row.decision_id
                    )
                )
            ).scalar_one_or_none()
            if (
                not decision.take
                and base is not None
                and base.would_take
                and base.result is not None
            ):
                row.outcome, row.r_multiple = f"skipped_{base.result}", base.r_multiple
                updated += 1
    return updated


_ = Decimal
