"""The decision pipeline: Trigger -> verified data -> bounded context -> analysts -> judge -> risk engine -> journal -> executor.

Implements ``TriggerProcessor``. Design rules (PRD section 3):

* LLM proposes, code disposes: the verdict is an INPUT to the risk engine; size, stop and target come only from it.
* Fail closed: every missing or unusable input BLOCKS the trade and names the reason; the AI is not asked to fill gaps.
* Every run - taken, declined, blocked or failed - writes one append-only decision with its reason chain (``trace``).
* Shadow mode judges and records the would-be risk decision but never executes; rules_only skips the LLM (flagged).
* The pipeline never calls a broker order method itself: execution happens only through ``Executor.execute``.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import select

from app.agents.analysts import AllAnalystsFailedError, Analyst, AnalystResult, run_analysts
from app.agents.context import (
    ANALYSTS,
    ContextInputs,
    ContextPackBuilder,
    ContextTooLargeError,
    MemoryRecall,
    NullMemory,
)
from app.agents.judge import Judge, JudgeResult, rules_only_verdict, unavailable_verdict
from app.agents.prompts import PromptRegistry
from app.core.enums import RiskAction, StrategyState, TradeProfile
from app.core.errors import ConfigError
from app.core.instruments import InstrumentMaster
from app.core.interfaces import Clock, IdGenerator, LLMProvider
from app.core.logging import get_logger
from app.core.models import (
    CalendarWindow,
    ChartContext,
    MarketSnapshot,
    NewsBundle,
    RiskDecision,
    TriggerEvent,
)
from app.core.strategy_config import StrategyConfig
from app.data.calendar import BlackoutResult, CalendarService, blackout, relevant_events
from app.data.chart import ChartBridge
from app.data.errors import DataError
from app.data.health import assess as assess_health
from app.data.news import NewsProvider
from app.data.snapshot import SnapshotBuilder
from app.execution.executor import ExecutionRequest, Executor
from app.llm.accounting import AccountingLLM, RunScope, UsageStore
from app.llm.pricing import PriceTable
from app.memory.features import regime_features, summary_text
from app.memory.recall import HashingEmbedder
from app.pipeline.archive import ContextArchive, InMemoryArchive
from app.pipeline.baseline import simulate_baseline
from app.pipeline.journal import DecisionJournal, JournalEntry
from app.pipeline.risk_inputs import RiskBundle, RiskInputsAssembler, RiskInputUnavailableError
from app.pipeline.track_record import DbTrackRecord
from app.platform.db.models import Strategy
from app.platform.db.session import Database
from app.risk.engine import assess
from app.skills.repository import SkillRepository
from app.triggers.dispatcher import ProcessContext, ProcessResult

log = get_logger(__name__)
Progress = Callable[["ProgressEvent"], Awaitable[None]]
PauseHook = Callable[[uuid.UUID, uuid.UUID, str], Awaitable[None]]
ResultHook = Callable[[TriggerEvent, JournalEntry, ProcessResult], Awaitable[None]]


@dataclass(frozen=True)
class ProgressEvent:
    """One stage of a run, for the dashboard's live view (SSE in Module 7)."""

    tenant_id: uuid.UUID
    trigger_id: uuid.UUID
    run_id: str
    stage: str  # started | data | context | analysts | judge | risk | journal | execution | done
    detail: str = ""


@dataclass
class PipelineDeps:
    db: Database
    clock: Clock
    ids: IdGenerator
    llm: LLMProvider  # the resilient provider; accounting is added per agent
    prices: PriceTable
    usage: UsageStore
    prompts: PromptRegistry
    skills: SkillRepository
    journal: DecisionJournal
    track: DbTrackRecord
    snapshot_builder: Callable[[object], SnapshotBuilder]  # data venue -> builder
    master: InstrumentMaster
    news: NewsProvider | None = None
    chart: ChartBridge | None = None
    calendar: CalendarService | None = None
    memory: MemoryRecall = field(default_factory=NullMemory)
    risk_inputs: RiskInputsAssembler | None = None
    executor: Executor | None = None
    archive: ContextArchive = field(default_factory=InMemoryArchive)
    progress: Progress | None = None
    on_pause: PauseHook | None = None
    on_result: ResultHook | None = (
        None  # told about every finished run (notifications, live views); failures are swallowed
    )
    context_budget_tokens: int = 24000
    embedder: HashingEmbedder = field(default_factory=HashingEmbedder)


class DecisionPipeline:
    def __init__(self, deps: PipelineDeps) -> None:
        self._d = deps

    async def _emit(self, event: TriggerEvent, run_id: str, stage: str, detail: str = "") -> None:
        if self._d.progress is None:
            return
        try:
            await self._d.progress(ProgressEvent(event.tenant_id, event.id, run_id, stage, detail))
        except Exception:  # a broken dashboard must never break a trade decision
            log.warning("progress_sink_failed", stage=stage)

    def _llm(self, scope: RunScope, agent: str, limit_usd: Decimal | None) -> LLMProvider:
        return AccountingLLM(
            self._d.llm, self._d.usage, self._d.prices, scope, agent, limit_usd=limit_usd
        )

    # ---- entry point ----------------------------------------------------------------------------
    async def process(self, event: TriggerEvent, ctx: ProcessContext) -> ProcessResult:
        d = self._d
        run_id = d.ids.new_id().hex
        entry = JournalEntry(
            event.tenant_id, d.ids.new_id(), event.id, event.strategy_id, run_id,
            instrument=event.instrument, timeframe=event.timeframe,
        )  # fmt: skip
        await self._emit(
            event, run_id, "started", f"{event.instrument} {event.timeframe} mode={ctx.mode.value}"
        )
        try:
            outcome = await self._decide(event, ctx, entry)
        except _Unjournalable:
            return ProcessResult("blocked", entry.block_reason)
        except Exception as exc:  # last resort: fail closed, but still leave the reason chain
            log.error("pipeline_error", exc_type=type(exc).__name__, trigger=str(event.id))
            entry.note(f"pipeline error: {type(exc).__name__}")
            entry.block_reason = f"pipeline error ({type(exc).__name__}); nothing was traded"
            entry.verdict = None
            entry.risk = None
            outcome = None
        if outcome is None:
            await d.journal.write(entry)
            await self._emit(event, run_id, "done", entry.block_reason or "")
            blocked = ProcessResult("blocked", entry.block_reason)
            await self._announce(event, entry, blocked)
            return blocked
        result = await self._finish(event, ctx, entry, outcome)
        await self._emit(event, run_id, "done", f"{result.status}: {result.reason or ''}")
        await self._announce(event, entry, result)
        return result

    async def _announce(
        self, event: TriggerEvent, entry: JournalEntry, result: ProcessResult
    ) -> None:
        if self._d.on_result is None:
            return
        try:
            await self._d.on_result(event, entry, result)
        except (
            Exception
        ) as exc:  # telling people must never undo or block a decision that is already journaled
            log.error("result_hook_failed", exc_type=type(exc).__name__)

    # ---- decide: everything up to and including the risk assessment ---------------------------------
    async def _decide(
        self, event: TriggerEvent, ctx: ProcessContext, e: JournalEntry
    ) -> RiskDecision | _Skip | None:
        d = self._d
        async with d.db.session(event.tenant_id) as s:
            strategy = (
                await s.execute(select(Strategy).where(Strategy.id == event.strategy_id))
            ).scalar_one_or_none()
        if strategy is None:
            e.block_reason = "unknown strategy"
            e.note("blocked: the trigger's strategy does not exist")
            raise _Unjournalable
        e.extra["strategy_state"] = strategy.state
        try:
            cfg = StrategyConfig.parse(strategy.config)
            profile = TradeProfile(strategy.profile)
        except (ConfigError, ValueError) as exc:
            e.block_reason = f"invalid strategy configuration: {exc}"
            e.note(e.block_reason)
            return None

        # 1. verified data (no LLM money is spent on data we would refuse to trade on)
        try:
            snapshot = await d.snapshot_builder(cfg.data_venue).build(
                event.instrument, event.timeframe
            )
        except DataError as exc:
            e.block_reason = f"market data unavailable ({exc.missing_input or exc.code})"
            e.note(e.block_reason)
            return None
        health = assess_health(snapshot)
        e.features = regime_features(snapshot, event, profile=profile.value)
        e.note(
            f"data: {'usable' if health.usable else 'NOT usable'}"
            + (f" blocking={list(health.blocking)}" if health.blocking else "")
            + (f" warnings={list(health.warnings)}" if health.warnings else "")
        )
        await self._emit(
            event,
            e.run_id,
            "data",
            "usable" if health.usable else f"blocked: {', '.join(health.blocking)}",
        )
        if not health.usable:
            e.block_reason = f"market data not usable: {', '.join(health.blocking)}"
            return None

        calendar_window, blackout_result = await self._calendar(event, e)

        # the rules-only counterfactual, for EVERY directional trigger (even ones the AI will decline): FR-M5-04
        if d.risk_inputs is not None:
            e.baseline = await simulate_baseline(
                d.risk_inputs, tenant_id=event.tenant_id, cfg=cfg, event=event, snapshot=snapshot, health=health,
                blackout=blackout_result, profile=profile,
            )  # fmt: skip
            if e.baseline is not None:
                e.note(
                    f"baseline: rules-only would {'take' if e.baseline.would_take else 'skip'} this trigger"
                )

        # 2. the verdict
        if not ctx.ai_review:
            reason = ctx.bypass_reason or ctx.mode.value
            e.verdict = rules_only_verdict(event, reason)
            e.note(
                f"AI review skipped ({reason}); rules signal forwarded flagged ai_reviewed=false"
            )
        else:
            await self._ai_verdict(event, ctx, e, cfg, strategy.name, snapshot, calendar_window)

        # 3. risk (deterministic)
        verdict = e.verdict
        assert verdict is not None
        if not verdict.take:
            e.note(
                f"no risk assessment: {'AI judge unavailable' if verdict.status == 'unavailable' else 'the verdict is take=false'}"
            )
            return _Skip()
        try:
            assembler = d.risk_inputs
            if assembler is None:
                raise RiskInputUnavailableError(
                    "no risk-input assembler is configured", missing_input="risk_inputs"
                )
            bundle: RiskBundle = await assembler.build(
                tenant_id=event.tenant_id,
                strategy_id=event.strategy_id,
                cfg=cfg,
                event=event,
                verdict=verdict,
                snapshot=snapshot,
                health=health,
                blackout=blackout_result,
                profile=profile,
            )
        except RiskInputUnavailableError as exc:
            e.block_reason = f"risk inputs unavailable: {exc.message}"
            e.note(e.block_reason)
            await self._emit(event, e.run_id, "risk", e.block_reason)
            return None
        risk = assess(bundle.inputs, bundle.limits)
        e.risk = risk
        vetoes = [r.rule for r in risk.reasons if r.outcome == "veto"]
        e.note(
            f"risk: {risk.action.value} size={risk.size} ruleset={risk.ruleset_version}"
            + (f" vetoes={vetoes}" if vetoes else "")
        )
        await self._emit(event, e.run_id, "risk", f"{risk.action.value} size={risk.size}")
        e.extra["broker_key"] = bundle.broker_key
        return risk

    async def _calendar(
        self, event: TriggerEvent, e: JournalEntry
    ) -> tuple[CalendarWindow | None, BlackoutResult]:
        d = self._d
        if d.calendar is None:
            return None, BlackoutResult(
                False, (), None, False, "no calendar configured; blackout ran blind"
            )
        window = await d.calendar.window()  # never raises: a down feed is reported in the window
        result = blackout(window, event.instrument, d.master, now=d.clock.now())
        if not window.feed_ok:
            e.note(f"calendar feed down: {window.note}")
        elif result.blocked:
            e.note(f"news blackout active until {result.until:%H:%MZ}")
        relevant = tuple(relevant_events(window, event.instrument, d.master))
        return window.model_copy(update={"events": relevant}), result

    async def _chart(self, event: TriggerEvent, e: JournalEntry) -> ChartContext:
        if self._d.chart is None:
            return ChartContext()
        try:
            ctx = await self._d.chart.capture(event.instrument, event.timeframe)
        except Exception as exc:  # a broken chart bridge must never break a trade decision
            e.note(f"chart unavailable ({type(exc).__name__})")
            return ChartContext()
        if ctx.available:
            e.note(f"chart: {len(ctx.indicator_values)} indicator values from TradingView")
        elif ctx.note and ctx.note != "no chart bridge configured":
            e.note(f"chart unavailable ({ctx.note})")
        return ctx

    async def _ai_verdict(
        self,
        event: TriggerEvent,
        ctx: ProcessContext,
        e: JournalEntry,
        cfg: StrategyConfig,
        strategy_name: str,
        snapshot: MarketSnapshot,
        calendar: CalendarWindow | None,
    ) -> None:
        d = self._d
        fallback = cfg.agents.judge_fallback
        scope = RunScope(event.tenant_id, e.run_id)
        limit = cfg.budget.max_llm_usd_per_day

        news: NewsBundle | None = None
        if d.news is not None:
            try:
                news = await d.news.fetch(event.instrument)
            except Exception as exc:
                e.note(f"news unavailable ({type(exc).__name__})")
        try:
            recalled = list(await d.memory.recall(event, snapshot, cfg.agents.recall_k))
        except Exception as exc:
            recalled = []
            e.note(f"memory recall unavailable ({type(exc).__name__})")
        try:
            track = await d.track.get(event.tenant_id, event.strategy_id)
        except Exception as exc:
            track = None
            e.note(f"track record unavailable ({type(exc).__name__})")
        try:
            skills = await d.skills.bound_skills(event.tenant_id, event.strategy_id)
        except Exception as exc:
            skills = []
            e.note(f"skills unavailable ({type(exc).__name__})")
        chart_ctx = await self._chart(event, e)
        inputs = ContextInputs(
            event=event,
            strategy_name=strategy_name,
            snapshot=snapshot,
            market_type=d.master.meta(d.master.normalize(event.instrument)).market_type.value,
            news=news,
            calendar=calendar,
            recalled=recalled,
            track_record=track,
            skills=skills,
            chart_indicators=tuple((i.name, str(i.value)) for i in chart_ctx.indicator_values),
            now=d.clock.now(),
        )
        builder = ContextPackBuilder(d.context_budget_tokens)
        roster = tuple(cfg.agents.roster)
        try:
            pack = builder.build(inputs, agents=roster)
        except ContextTooLargeError as exc:
            e.note(f"context: {exc.message}")
            e.verdict = unavailable_verdict(event, "context_too_large", fallback)
            e.extra["fallback"] = fallback
            return
        e.context_hash = pack.context_hash
        e.skill_versions = pack.skill_versions
        e.extra["truncations"] = pack.truncations
        e.context_ref = await d.archive.put(
            event.tenant_id,
            pack.context_hash,
            {
                "views": {
                    a: {"parts": v.parts, "hash": v.text_hash, "tokens": v.tokens}
                    for a, v in pack.views.items()
                }
            },
        )
        e.note(
            f"context: {pack.context_hash[:12]} tokens<={max(v.tokens for v in pack.views.values())}"
            + (f" truncated={pack.truncations}" if pack.truncations else "")
        )
        await self._emit(event, e.run_id, "context", pack.context_hash[:12])

        def llm_for(agent: str) -> LLMProvider:
            return self._llm(scope, agent, limit)

        analysts = [Analyst(name, llm_for, d.prompts) for name in roster if name in ANALYSTS]
        try:
            results = await run_analysts(analysts, pack.views)
        except AllAnalystsFailedError as exc:
            e.note(f"analysts: {exc.message}")
            e.verdict = unavailable_verdict(event, "all_analysts_failed", fallback)
            e.extra["fallback"] = fallback
            return
        e.reports = [r.report for r in results]
        e.extra["analysts"] = {r.agent: _analyst_status(r) for r in results}
        e.note(
            "analysts: "
            + ", ".join(
                f"{r.agent}={'failed:' + str(r.report.error) if r.report.failed else 'ok'}"
                for r in results
            )
        )
        await self._emit(
            event,
            e.run_id,
            "analysts",
            f"{sum(1 for r in results if not r.report.failed)}/{len(results)} ok",
        )

        judge = Judge(self._llm(scope, "judge", limit), d.prompts, fallback=fallback)
        jview = builder.judge_view(pack, e.reports)
        outcome: JudgeResult = await judge.decide(jview, event, snapshot)
        e.verdict = outcome.verdict
        e.prompt_version = outcome.prompt_version
        e.model_id = outcome.model_id
        if (
            scope.stats.cached_calls
        ):  # FR-M9-02: never let a replayed answer pass as a fresh judgment
            e.extra["cached_judgment"] = {
                "cached_calls": scope.stats.cached_calls,
                "calls": scope.stats.calls,
            }
            e.note(
                f"CACHED JUDGMENT: {scope.stats.cached_calls} of {scope.stats.calls} model calls were replayed from the cache"
            )
        if outcome.fallback_used:
            e.extra["fallback"] = fallback
        e.note(
            f"judge: take={outcome.verdict.take} confidence={outcome.verdict.confidence} status={outcome.verdict.status}"
            + (f" notes={list(outcome.notes)}" if outcome.notes else "")
            + (f" error={outcome.error}" if outcome.error else "")
        )
        await self._emit(
            event,
            e.run_id,
            "judge",
            f"take={outcome.verdict.take} confidence={outcome.verdict.confidence}",
        )

    # ---- finish: journal, then (maybe) execute ----------------------------------------------------
    async def _finish(
        self,
        event: TriggerEvent,
        ctx: ProcessContext,
        e: JournalEntry,
        outcome: RiskDecision | _Skip,
    ) -> ProcessResult:
        d = self._d
        if e.verdict is not None:
            e.features["confidence"] = _confidence_token(
                e.verdict.confidence if e.verdict.ai_reviewed else None
            )
            e.features["skills"] = ",".join(sorted(s["slug"] for s in e.skill_versions)) or "none"
            e.extra["features"] = dict(e.features)
            summary = summary_text(e.features)
            e.memory = (summary, d.embedder.embed(summary))
        cost = await d.usage.run_cost(event.tenant_id, e.run_id)
        e.extra["cost"] = {
            "calls": cost.calls,
            "usd": str(cost.priced_cost_usd),
            "unpriced_calls": cost.unpriced_calls,
        }
        verdict = e.verdict
        assert verdict is not None
        risk = e.risk
        await d.journal.write(e)
        await self._emit(event, e.run_id, "journal", str(e.decision_id))
        if risk is not None and risk.pause_strategy and d.on_pause is not None:
            try:
                await d.on_pause(
                    event.tenant_id, event.strategy_id, "drawdown cap reached (risk engine)"
                )
            except Exception:
                log.error("pause_hook_failed", strategy=str(event.strategy_id))
        if not verdict.take:
            return ProcessResult("judged", verdict.thesis[:300])
        if risk is None:
            return ProcessResult("blocked", e.block_reason)
        if risk.action is RiskAction.VETO:
            reasons = [r.detail for r in risk.reasons if r.outcome == "veto"][:3]
            return ProcessResult("blocked", "risk engine vetoed: " + "; ".join(reasons))
        if not ctx.allow_execution:
            return ProcessResult(
                "judged",
                f"approved by risk ({risk.action.value}) but execution is not allowed in {ctx.mode.value} mode",
            )
        if risk.requires_manual_confirm:
            return ProcessResult("judged", "approved by risk; waiting for manual confirmation")
        if d.executor is None or verdict.direction is None:
            return ProcessResult("judged", "approved by risk; no executor is configured")
        broker_key = str(e.extra.get("broker_key", ""))
        await self._emit(event, e.run_id, "execution", broker_key)
        try:
            result = await d.executor.execute(
                ExecutionRequest(
                    live_authorized=e.extra.get("strategy_state") == StrategyState.LIVE.value,
                    tenant_id=event.tenant_id,
                    strategy_id=event.strategy_id,
                    decision_id=e.decision_id,
                    broker_key=broker_key,
                    instrument=event.instrument,
                    side=verdict.direction,
                    mode=ctx.mode,
                    risk=risk,
                )
            )
        except Exception as exc:
            log.error("execution_error", exc_type=type(exc).__name__)
            return ProcessResult("blocked", f"execution failed ({type(exc).__name__})")
        if result.status == "executed":
            return ProcessResult("executed", result.message)
        return ProcessResult("blocked", f"{result.status}: {result.message}")


class _Skip:
    """Marker: the run ended at a take=false verdict (journal it, execute nothing)."""


class _Unjournalable(Exception):
    """The trigger points at a strategy that does not exist: a decision row cannot reference it."""


def _confidence_token(confidence: int | None) -> str:
    return "none" if confidence is None else f"{min(confidence // 10 * 10, 90)}s"


def _analyst_status(r: AnalystResult) -> dict[str, object]:
    return {
        "failed": r.report.failed,
        "error": r.report.error,
        "attempts": r.attempts,
        "downgraded_claims": r.downgraded_claims,
    }
