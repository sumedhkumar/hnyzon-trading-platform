"""Confidence calibration (FR-M8-04): is "70% confident" followed by ~70% wins?

Pure maths (`assess`) plus a service that recomputes a strategy's status from its closed, AI-reviewed trades and stores a
snapshot. The stored status is what the risk engine reads (``CalibrationSource``): until a strategy has enough trades and a
small enough calibration error, its stated confidence may NOT gate automatic execution (FR-M6-09).

* buckets of `bucket_width` confidence points; per bucket: n, mean stated confidence, realised win rate;
* ECE (expected calibration error) = sum(n_b / N * |win_rate_b - mean_confidence_b|);
* Brier = mean((confidence/100 - won)^2);
* CALIBRATED needs N >= min_samples, at least `min_buckets` populated buckets and ECE <= tolerance. Breakeven trades carry
  no information about confidence and are excluded.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select

from app.core.enums import CalibrationStatus, OutcomeResult
from app.core.interfaces import Clock, IdGenerator
from app.platform import audit
from app.platform.db.models import CalibrationSnapshotRow, DecisionRow, OutcomeRow
from app.platform.db.session import Database

ZERO = Decimal(0)
HUNDRED = Decimal(100)


@dataclass(frozen=True)
class CalibrationConfig:
    min_samples: int = 30
    tolerance: Decimal = Decimal("0.10")  # max acceptable ECE (10 percentage points)
    min_buckets: int = 2
    bucket_width: int = 10

    def as_dict(self) -> dict[str, object]:
        return {
            "min_samples": self.min_samples,
            "tolerance": str(self.tolerance),
            "min_buckets": self.min_buckets,
            "bucket_width": self.bucket_width,
        }


@dataclass(frozen=True)
class Bucket:
    lo: int
    hi: int
    n: int
    mean_confidence: Decimal
    win_rate: Decimal

    def as_dict(self) -> dict[str, object]:
        return {
            "lo": self.lo,
            "hi": self.hi,
            "n": self.n,
            "mean_confidence": str(self.mean_confidence),
            "win_rate": str(self.win_rate),
        }


@dataclass(frozen=True)
class CalibrationResult:
    status: CalibrationStatus
    samples: int
    ece: Decimal | None
    brier: Decimal | None
    buckets: tuple[Bucket, ...]
    reason: str


def curve(pairs: list[tuple[int, bool]], width: int = 10) -> list[Bucket]:
    grouped: dict[int, list[tuple[int, bool]]] = {}
    for conf, won in pairs:
        grouped.setdefault(min(conf // width, (100 - 1) // width), []).append((conf, won))
    out: list[Bucket] = []
    for index in sorted(grouped):
        rows = grouped[index]
        n = len(rows)
        out.append(
            Bucket(
                index * width,
                index * width + width,
                n,
                (Decimal(sum(c for c, _ in rows)) / n).quantize(Decimal("0.01")),
                (Decimal(sum(1 for _, w in rows if w)) / n).quantize(Decimal("0.0001")),
            )  # fmt: skip
        )
    return out


def assess(
    pairs: list[tuple[int, bool]], cfg: CalibrationConfig | None = None
) -> CalibrationResult:
    cfg = cfg or CalibrationConfig()
    n = len(pairs)
    buckets = curve(pairs, cfg.bucket_width)
    if n == 0:
        return CalibrationResult(
            CalibrationStatus.NOT_CALIBRATED, 0, None, None, (), "no closed AI-reviewed trades yet"
        )
    ece = sum(
        (Decimal(b.n) / n * abs(b.win_rate - b.mean_confidence / HUNDRED) for b in buckets), ZERO
    ).quantize(Decimal("0.0001"))
    brier = (
        sum(((Decimal(c) / HUNDRED - (1 if w else 0)) ** 2 for c, w in pairs), ZERO) / n
    ).quantize(Decimal("0.0001"))
    if n < cfg.min_samples:
        return CalibrationResult(
            CalibrationStatus.NOT_CALIBRATED,
            n,
            ece,
            brier,
            tuple(buckets),
            f"only {n} trades; {cfg.min_samples} are needed",
        )
    if len(buckets) < cfg.min_buckets:
        return CalibrationResult(
            CalibrationStatus.NOT_CALIBRATED,
            n,
            ece,
            brier,
            tuple(buckets),
            f"confidence barely varies ({len(buckets)} bucket(s)); calibration cannot be judged",
        )
    if ece > cfg.tolerance:
        return CalibrationResult(
            CalibrationStatus.NOT_CALIBRATED,
            n,
            ece,
            brier,
            tuple(buckets),
            f"ECE {ece} exceeds the tolerance {cfg.tolerance}",
        )
    return CalibrationResult(
        CalibrationStatus.CALIBRATED,
        n,
        ece,
        brier,
        tuple(buckets),
        f"ECE {ece} within {cfg.tolerance} over {n} trades",
    )


class CalibrationService:
    def __init__(
        self, db: Database, clock: Clock, ids: IdGenerator, config: CalibrationConfig | None = None
    ) -> None:
        self._db, self._clock, self._ids, self._cfg = db, clock, ids, config or CalibrationConfig()

    async def pairs(self, tenant_id: uuid.UUID, strategy_id: uuid.UUID) -> list[tuple[int, bool]]:
        async with self._db.session(tenant_id) as s:
            rows = (
                await s.execute(
                    select(DecisionRow.confidence, OutcomeRow.result)
                    .join(OutcomeRow, OutcomeRow.decision_id == DecisionRow.id)
                    .where(
                        DecisionRow.strategy_id == strategy_id,
                        DecisionRow.ai_reviewed.is_(True),
                        DecisionRow.confidence.is_not(None),
                    )
                )
            ).all()
        return [
            (int(c), r == OutcomeResult.WIN.value)
            for c, r in rows
            if c is not None and r != OutcomeResult.BREAKEVEN.value
        ]

    async def recompute(self, tenant_id: uuid.UUID, strategy_id: uuid.UUID) -> CalibrationResult:
        result = assess(await self.pairs(tenant_id, strategy_id), self._cfg)
        previous = await self.latest_status(tenant_id, strategy_id)
        async with self._db.session(tenant_id) as s:
            s.add(
                CalibrationSnapshotRow(
                    id=self._ids.new_id(),
                    tenant_id=tenant_id,
                    strategy_id=strategy_id,
                    status=result.status.value,
                    samples=result.samples,
                    ece=result.ece,
                    brier=result.brier,
                    buckets=[b.as_dict() for b in result.buckets],
                    config={**self._cfg.as_dict(), "reason": result.reason},
                    computed_at=self._clock.now(),
                )  # fmt: skip
            )
        if previous != result.status:
            await audit.append(self._db, tenant_id, self._clock, self._ids, actor="system:calibration", action="calibration.status_changed",
                               target=str(strategy_id), before=previous.value if previous else None, after=result.status.value)  # fmt: skip
        return result

    async def latest(
        self, tenant_id: uuid.UUID, strategy_id: uuid.UUID
    ) -> CalibrationSnapshotRow | None:
        async with self._db.session(tenant_id) as s:
            return (
                await s.execute(
                    select(CalibrationSnapshotRow).where(CalibrationSnapshotRow.strategy_id == strategy_id).order_by(CalibrationSnapshotRow.computed_at.desc()).limit(1)
                )
            ).scalars().first()  # fmt: skip

    async def latest_status(
        self, tenant_id: uuid.UUID, strategy_id: uuid.UUID
    ) -> CalibrationStatus | None:
        row = await self.latest(tenant_id, strategy_id)
        return CalibrationStatus(row.status) if row else None

    async def status(self, tenant_id: uuid.UUID, strategy_id: uuid.UUID) -> CalibrationStatus:
        """``CalibrationSource`` for the risk-input assembler: unknown means NOT calibrated (fail closed)."""
        return await self.latest_status(tenant_id, strategy_id) or CalibrationStatus.NOT_CALIBRATED
