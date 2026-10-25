"""Weekly review job (FR-M8-06): measure the week, then PROPOSE - never apply - a skill change.

The numbers are computed by code, never by the model:

* metrics and the rules-vs-AI comparison for the week;
* target-achievement ratio  = trades that ended at their take-profit / (take-profit + stop-loss exits);
* SL-hunting rate           = stopped-out trades whose original take-profit was reached within the following window
                              (3x the strategy's average hold, at least 4 bars) according to the real price path;
* behaviour notes           = overtrading days, revenge entries (within 15 minutes of a loss), off-session entries,
                              each with trade ids.

If a language model and a review skill are available, it may DRAFT an edited strategy skill from those findings; the draft
becomes a ``SkillDiffProposal`` with the evidence trade ids and waits for a person. Nothing is ever auto-applied.
"""

from __future__ import annotations

import json
import statistics
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from app.agents.runner import run_structured
from app.core.interfaces import Clock, IdGenerator, LLMProvider, MarketDataProvider
from app.core.logging import get_logger
from app.core.models.ops import LLMRequest
from app.data.providers.base import timeframe_delta
from app.llm.errors import LLMError
from app.memory.analytics import AnalyticsService
from app.memory.metrics import TradeRecord, compute
from app.platform import audit
from app.platform.db.models import PositionRecord, Strategy, WeeklyReviewRow
from app.platform.db.session import Database
from app.skills.proposals import ProposalError, SkillProposalService
from app.skills.repository import SkillRepository
from app.skills.retrieval import select_sections

log = get_logger(__name__)
REVENGE_WINDOW = timedelta(minutes=15)
MIN_TRADES_FOR_PROPOSAL = 20


def week_of(moment: datetime) -> datetime:
    base = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    return base - timedelta(days=base.weekday())


@dataclass
class Finding:
    kind: str  # overtrading | revenge_trading | off_session | sl_hunting | target_achievement
    detail: str
    trade_ids: list[str] = field(default_factory=list)


@dataclass
class ReviewReport:
    strategy: str
    week_start: datetime
    metrics: dict[str, object]
    ab_summary: str
    target_achievement: dict[str, object]
    sl_hunting: dict[str, object]
    findings: list[Finding]
    proposal_id: uuid.UUID | None = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "strategy": self.strategy, "week_start": self.week_start.isoformat(), "metrics": self.metrics, "ab": self.ab_summary,
            "target_achievement": self.target_achievement, "sl_hunting": self.sl_hunting, "notes": self.notes,
            "findings": [{"kind": f.kind, "detail": f.detail, "trade_ids": f.trade_ids} for f in self.findings],
            "proposal_id": str(self.proposal_id) if self.proposal_id else None,
        }  # fmt: skip


class ProposalDraft(BaseModel):
    """What the model is asked to return: a full replacement text for ONE skill plus why."""

    model_config = ConfigDict(extra="ignore")
    skill_slug: str = Field(min_length=2, max_length=64)
    summary: str = Field(min_length=3, max_length=1000)
    new_text: str = Field(min_length=50, max_length=20000)


# ---- pure analysis ------------------------------------------------------------------------------------------------------
def exit_kind(
    close_price: Decimal | None, sl: Decimal | None, tp: Decimal | None, reason: str | None
) -> str:
    """tp | sl | other. Uses the recorded reason when the venue gave one, else the exit price against the levels."""
    if reason in ("tp", "sl"):
        return reason
    if close_price is None:
        return "other"
    for kind, level in (("tp", tp), ("sl", sl)):
        if (
            level is not None
            and level != 0
            and abs(close_price - level) / level <= Decimal("0.001")
        ):
            return kind
    return "other"


def overtrading(trades: list[TradeRecord]) -> Finding | None:
    per_day = Counter(t.opened_at.date() for t in trades)
    if len(per_day) < 2:
        return None
    typical = statistics.median(per_day.values())
    limit = max(typical * 2, 5)
    heavy = [d for d, n in per_day.items() if n > limit]
    if not heavy:
        return None
    ids = [t.trade_id for t in trades if t.opened_at.date() in heavy]
    return Finding(
        "overtrading",
        f"{len(heavy)} day(s) with more than {limit:g} trades (typical day: {typical:g})",
        ids,
    )


def revenge_entries(trades: list[TradeRecord]) -> Finding | None:
    ordered = sorted(trades, key=lambda t: t.opened_at)
    hits: list[str] = []
    for i, t in enumerate(ordered):
        for earlier in ordered[:i]:
            if (
                earlier.instrument == t.instrument
                and earlier.r < 0
                and timedelta(0) <= t.opened_at - earlier.closed_at <= REVENGE_WINDOW
            ):
                hits.append(t.trade_id)
                break
    return (
        Finding(
            "revenge_trading",
            f"{len(hits)} entr{'y' if len(hits) == 1 else 'ies'} within 15 minutes of a loss on the same instrument",
            hits,
        )
        if hits
        else None
    )


def off_session(trades: list[TradeRecord], allowed: tuple[str, ...]) -> Finding | None:
    if not allowed:
        return None
    hits = [t.trade_id for t in trades if t.session and t.session not in allowed]
    return (
        Finding(
            "off_session",
            f"{len(hits)} trade(s) opened outside the allowed sessions {list(allowed)}",
            hits,
        )
        if hits
        else None
    )


class WeeklyReviewService:
    def __init__(
        self, db: Database, clock: Clock, ids: IdGenerator, analytics: AnalyticsService, skills: SkillRepository, proposals: SkillProposalService,
        *, provider: MarketDataProvider | None = None, llm: LLMProvider | None = None, allowed_sessions: tuple[str, ...] = (),
    ) -> None:  # fmt: skip
        self._db, self._clock, self._ids = db, clock, ids
        self._analytics, self._skills, self._proposals = analytics, skills, proposals
        self._provider, self._llm, self._allowed = provider, llm, allowed_sessions

    async def run(
        self,
        tenant_id: uuid.UUID,
        strategy_id: uuid.UUID,
        week_start: datetime | None = None,
        *,
        force: bool = False,
    ) -> ReviewReport:
        start = week_start or week_of(self._clock.now() - timedelta(days=7))
        end = start + timedelta(days=7)
        async with self._db.session(tenant_id) as s:
            strategy = (
                await s.execute(select(Strategy).where(Strategy.id == strategy_id))
            ).scalar_one()
            existing = (
                await s.execute(
                    select(WeeklyReviewRow).where(
                        WeeklyReviewRow.strategy_id == strategy_id,
                        WeeklyReviewRow.week_start == start,
                    )
                )
            ).scalar_one_or_none()
            positions = {
                p.decision_id: p
                for p in (
                    await s.execute(
                        select(PositionRecord).where(PositionRecord.strategy_id == strategy_id)
                    )
                ).scalars()
            }
        if existing is not None and not force:
            return _from_row(strategy.name, start, existing)
        trades = [
            t
            for t in await self._analytics.ai_trades(tenant_id, strategy_id)
            if start <= t.closed_at < end
        ]
        ab = await self._analytics.ab(tenant_id, strategy_id, since=start)
        findings = [
            f
            for f in (
                overtrading(trades),
                revenge_entries(trades),
                off_session(trades, self._allowed),
            )
            if f
        ]
        target = self._target_achievement(trades, positions)
        hunting, hunt_finding = await self._sl_hunting(trades, positions, strategy.timeframe)
        if hunt_finding:
            findings.append(hunt_finding)
        report = ReviewReport(
            strategy.name, start, compute(trades).as_dict(), ab.summary, target, hunting, findings,
            notes=[] if trades else ["no closed trades this week: nothing to review"],
        )  # fmt: skip
        if len(trades) >= MIN_TRADES_FOR_PROPOSAL and findings and self._llm is not None:
            report.proposal_id = await self._propose(
                tenant_id, strategy_id, report, trades, findings
            )
        elif len(trades) < MIN_TRADES_FOR_PROPOSAL:
            report.notes.append(
                f"{len(trades)} trades is below the {MIN_TRADES_FOR_PROPOSAL} needed to propose a skill change"
            )
        async with self._db.session(tenant_id) as s:
            if existing is not None:
                existing.report, existing.proposal_id = report.as_dict(), report.proposal_id
            else:
                s.add(WeeklyReviewRow(id=self._ids.new_id(), tenant_id=tenant_id, strategy_id=strategy_id, week_start=start, report=report.as_dict(), proposal_id=report.proposal_id, created_at=self._clock.now()))  # fmt: skip
        await audit.append(self._db, tenant_id, self._clock, self._ids, actor="system:weekly-review", action="review.completed", target=str(strategy_id),
                           after={"week": start.isoformat(), "trades": len(trades), "findings": [f.kind for f in findings], "proposal": str(report.proposal_id) if report.proposal_id else None})  # fmt: skip
        return report

    @staticmethod
    def _target_achievement(
        trades: list[TradeRecord], positions: dict[uuid.UUID, PositionRecord]
    ) -> dict[str, object]:
        kinds: Counter[str] = Counter()
        for t in trades:
            p = positions.get(uuid.UUID(t.trade_id))
            kinds[
                exit_kind(
                    p.close_price if p else None,
                    p.sl if p else None,
                    p.tp if p else None,
                    p.close_reason if p else None,
                )
            ] += 1
        decided = kinds["tp"] + kinds["sl"]
        return {
            "tp": kinds["tp"],
            "sl": kinds["sl"],
            "other": kinds["other"],
            "ratio": str((Decimal(kinds["tp"]) / decided).quantize(Decimal("0.0001")))
            if decided
            else None,
            "sample": decided,
        }

    async def _sl_hunting(
        self, trades: list[TradeRecord], positions: dict[uuid.UUID, PositionRecord], timeframe: str
    ) -> tuple[dict[str, object], Finding | None]:
        stopped = []
        for t in trades:
            p = positions.get(uuid.UUID(t.trade_id))
            if (
                p
                and p.tp
                and exit_kind(p.close_price, p.sl, p.tp, p.close_reason) == "sl"
                and p.closed_at
            ):
                stopped.append((t, p))
        if not stopped:
            return {"stopped": 0, "hunted": 0, "rate": None, "note": "no stop-outs this week"}, None
        if self._provider is None:
            return {
                "stopped": len(stopped),
                "hunted": None,
                "rate": None,
                "note": "no price history source configured",
            }, None
        tf = timeframe_delta(timeframe)
        holds = [t.hold_seconds for t, _ in stopped]
        window = max(timedelta(seconds=3 * (sum(holds) / len(holds))), tf * 4)
        hunted: list[str] = []
        candles = await self._provider.ohlcv(
            stopped[0][1].instrument, timeframe, 500, as_of=self._clock.now()
        )
        for t, p in stopped:
            assert p.closed_at and p.tp
            after = [c for c in candles if p.closed_at <= c.time < p.closed_at + window]
            reached = any((c.high >= p.tp) if p.side == "buy" else (c.low <= p.tp) for c in after)
            if after and reached:
                hunted.append(t.trade_id)
        rate = (Decimal(len(hunted)) / len(stopped)).quantize(Decimal("0.0001"))
        finding = (
            Finding(
                "sl_hunting",
                f"{len(hunted)} of {len(stopped)} stopped trades later reached their original target within {window}",
                hunted,
            )
            if hunted
            else None
        )
        return {
            "stopped": len(stopped),
            "hunted": len(hunted),
            "rate": str(rate),
            "window_minutes": int(window.total_seconds() // 60),
        }, finding

    async def _propose(
        self,
        tenant_id: uuid.UUID,
        strategy_id: uuid.UUID,
        report: ReviewReport,
        trades: list[TradeRecord],
        findings: list[Finding],
    ) -> uuid.UUID | None:
        assert self._llm is not None
        bound = await self._skills.bound_skills(tenant_id, strategy_id)
        strategy_skills = [s for s in bound if "review" not in s.doc.agents]
        if not strategy_skills:
            report.notes.append("no strategy skill is bound: nothing to propose a change to")
            return None
        review_skills = await self._review_skill_text(tenant_id)
        target = strategy_skills[0]
        prompt = (
            "You review one week of a trading strategy. Propose ONE conservative edit to the strategy skill below, based ONLY on the "
            "measured findings. Do not invent numbers. Return JSON {\"skill_slug\", \"summary\", \"new_text\"} where new_text is the FULL "
            "replacement skill text (same front matter and the four standard sections).\n\n"
            f"MEASURED REPORT:\n{json.dumps(report.as_dict(), default=str)[:6000]}\n\nREVIEW METHOD:\n{review_skills}\n\n"
            f"STRATEGY SKILL ({target.ref.slug}@{target.ref.version}):\n{target.doc.content}"
        )  # fmt: skip
        try:
            result = await run_structured(
                self._llm,
                LLMRequest(
                    tier="deep",
                    system="You are a careful trading-process reviewer.",
                    prompt=prompt,
                    max_tokens=6000,
                    json_schema_name="skill_proposal",
                    agent="review",
                ),
                ProposalDraft.model_validate,
            )
            draft: ProposalDraft = result.value
            if draft.skill_slug != target.ref.slug:
                report.notes.append(
                    f"the draft targeted '{draft.skill_slug}', not the bound skill; discarded"
                )
                return None
            proposal = await self._proposals.propose(
                tenant_id, target.ref.slug, proposed_by="agent:weekly-review", evidence_trade_ids=sorted({i for f in findings for i in f.trade_ids}) or [t.trade_id for t in trades[:20]],
                summary=draft.summary, new_text=draft.new_text, base_version=target.ref.version,
            )  # fmt: skip
            return proposal.id
        except (LLMError, ProposalError, ValueError) as exc:
            log.warning("review_proposal_discarded", reason=type(exc).__name__)
            report.notes.append(f"no proposal produced ({type(exc).__name__}: {str(exc)[:120]})")
            return None
        except Exception as exc:  # security loader / diff errors from a hostile or malformed draft
            report.notes.append(f"the draft was refused ({type(exc).__name__})")
            return None

    async def _review_skill_text(self, tenant_id: uuid.UUID) -> str:
        names = ("weekly-performance", "sl-hunting", "target-achievement", "behavior-notes")
        resolved = []
        for slug in names:
            try:
                resolved.append(await self._skills.get(tenant_id, slug))
            except Exception:  # noqa: S112 - a missing review skill just means less method text in the prompt
                continue
        return (
            select_sections(
                resolved, agent="review", market_type="forex", timeframe="H1", max_chars=5000
            ).text
            or "(review skills are not installed)"
        )


def _from_row(name: str, start: datetime, row: WeeklyReviewRow) -> ReviewReport:
    data = row.report
    return ReviewReport(
        name, start, data["metrics"], data["ab"], data["target_achievement"], data["sl_hunting"],
        [Finding(f["kind"], f["detail"], f["trade_ids"]) for f in data["findings"]], row.proposal_id, list(data.get("notes", [])),
    )  # fmt: skip
