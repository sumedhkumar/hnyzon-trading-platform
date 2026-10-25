"""Run a replay for a strategy from the dashboard (FR-M9-01/02/03/08): a scratch database, the same pipeline, a stored report.

Safety properties, all by construction:

* **Nothing leaves the machine except model calls.** The scratch stack has no notification channels, no approval links and only the
  built-in paper broker; a replay cannot touch a real account or send a message.
* **Your live journal is untouched.** The replay writes to a throw-away SQLite database that is deleted afterwards; only the final
  report is stored (``backtest_run``).
* **Model money is bounded and explicit.** A non-offline LLM needs ``confirm_llm_cost`` and the strategy's daily LLM budget applies
  per replayed day; answers are cached in the real database, so a repeated replay is free and identical (labelled "cached judgment").
* **No look-ahead.** Data comes through ``ClockGuardedProvider``.
* The confidence gate is treated as OPEN during a replay (otherwise ``auto`` could never trade without a person). The report says so.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select

from app.backtest.cache import CachedLLM
from app.backtest.replay import (
    ClockGuardedProvider,
    ReplayEngine,
    ReplayFeed,
    recorded_signals,
    rule_signals,
)
from app.composition import Stack, _data_providers, _spec_for, build_stack
from app.core.clock import FakeClock, SequentialIdGenerator
from app.core.enums import CalibrationStatus, Side, StrategyState, TriggerSource, Venue
from app.core.errors import HnyzonError
from app.core.interfaces import MarketDataProvider
from app.core.logging import get_logger
from app.core.strategy_config import StrategyConfig
from app.data.providers.base import timeframe_delta
from app.data.providers.fake import CsvReplayProvider
from app.data.providers.registry import ProviderRegistry
from app.execution.outcomes import OutcomeRecorder
from app.execution.reconciler import Reconciler
from app.pipeline.archive import InMemoryArchive
from app.pipeline.baseline import BaselineResolver
from app.platform.db import models as m
from app.platform.db.models import BacktestRunRow, Base, Strategy
from app.platform.db.session import Database
from app.platform.kv import InMemoryKV
from app.platform.risk_limits import TENANT_SCOPE
from app.risk.limits_policy import LimitsRecord
from app.triggers.normalize import NormalizedSignal

log = get_logger(__name__)
MAX_BARS = 4000
MAX_SIGNALS = 400


class BacktestError(HnyzonError):
    code = "backtest_error"


class SignalSpec(BaseModel):
    """Where the historical triggers come from."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["rule", "every_n_bars", "alerts"] = "rule"
    every_n_bars: int = Field(default=16, ge=1, le=2000)
    direction: Literal["buy", "sell"] = "buy"
    alerts: list[tuple[datetime, Literal["buy", "sell"]]] = Field(
        default_factory=list, max_length=MAX_SIGNALS
    )


class BacktestParams(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: datetime
    end: datetime
    signals: SignalSpec = Field(default_factory=SignalSpec)
    use_cache: bool = True
    confirm_llm_cost: bool = False
    max_llm_usd: float = Field(default=2.0, gt=0, le=1000)

    @model_validator(mode="after")
    def _window(self) -> BacktestParams:
        if self.end <= self.start:
            raise ValueError("end must be after start")
        return self


class HistoryProviders:
    """Replayable market data for a replay clock: user-supplied CSVs when configured, else the offline synthetic source."""

    def __init__(self, stack: Stack, clock: FakeClock) -> None:
        self._stack, self._clock = stack, clock

    def build(self) -> ProviderRegistry:
        settings = self._stack.settings
        registry = ProviderRegistry()
        base: dict[Venue, MarketDataProvider]
        if settings.replay_data_dir:
            csv = CsvReplayProvider(
                Path(settings.replay_data_dir), self._clock, master=self._stack.master
            )
            base = {
                v: csv for v in (Venue.MT5, Venue.DHAN, Venue.BYBIT, Venue.PAPER, Venue.YFINANCE)
            }
        elif settings.data_provider == "fake":
            fake = _data_providers(settings, self._clock, self._stack.master)
            base = {v: fake.get(v) for v in fake.venues()}
        else:
            raise BacktestError(
                f"the '{settings.data_provider}' data source cannot be replayed: set HNYZON_REPLAY_DATA_DIR to a folder of "
                "<INSTRUMENT>_<TIMEFRAME>.csv files (time,open,high,low,close,volume) or use the offline demo data",
                missing_input="replay_data",
            )
        for venue, provider in base.items():
            registry.register(venue, ClockGuardedProvider(provider, self._clock))
        return registry


class AlwaysOpenGate:
    """Replay has no human to confirm anything, so the calibration gate is open (and the report says so)."""

    async def status(self, tenant_id: uuid.UUID, strategy_id: uuid.UUID) -> CalibrationStatus:
        return CalibrationStatus.CALIBRATED


class BacktestService:
    def __init__(self, stack: Stack) -> None:
        self._stack = stack
        self._tasks: set[asyncio.Task[None]] = set()

    async def start(
        self, tenant: uuid.UUID, strategy_id: uuid.UUID, params: BacktestParams
    ) -> uuid.UUID:
        stack = self._stack
        async with stack.db.session(tenant) as s:
            strategy = (
                await s.execute(select(Strategy).where(Strategy.id == strategy_id))
            ).scalar_one_or_none()
        if strategy is None:
            raise BacktestError("unknown strategy", missing_input="strategy")
        if stack.settings.llm_provider != "fake" and not params.confirm_llm_cost:
            raise BacktestError(
                f"this replay calls the real model ('{stack.settings.llm_provider}') and will cost money (budget ${params.max_llm_usd:.2f}); confirm it explicitly",
                missing_input="confirm_llm_cost",
            )
        bars = (params.end - params.start) / timeframe_delta(strategy.timeframe)
        if bars > MAX_BARS:
            raise BacktestError(
                f"that window is {int(bars)} bars; the limit is {MAX_BARS}. Shorten it.",
                missing_input="window",
            )
        HistoryProviders(
            stack, FakeClock(params.start)
        ).build()  # fail fast when the data source cannot be replayed
        run_id = stack.ids.new_id()
        async with stack.db.session(tenant) as s:
            s.add(
                BacktestRunRow(
                    id=run_id,
                    tenant_id=tenant,
                    strategy_id=strategy_id,
                    status="running",
                    params=params.model_dump(mode="json"),
                    created_at=stack.clock.now(),
                )
            )
        task = asyncio.create_task(
            self.execute(tenant, strategy_id, run_id, params), name=f"backtest:{run_id}"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return run_id

    async def wait(self) -> None:
        await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def execute(
        self, tenant: uuid.UUID, strategy_id: uuid.UUID, run_id: uuid.UUID, params: BacktestParams
    ) -> None:
        stack = self._stack
        report: dict[str, Any] | None = None
        error: str | None = None
        try:
            report = await self._replay(tenant, strategy_id, params)
        except HnyzonError as exc:
            error = exc.message[:300]
        except Exception as exc:
            log.error("backtest_failed", exc_type=type(exc).__name__)
            error = f"the replay failed ({type(exc).__name__})"
        async with stack.db.session(tenant) as s:
            row = (
                await s.execute(select(BacktestRunRow).where(BacktestRunRow.id == run_id))
            ).scalar_one()
            row.status, row.report, row.error, row.finished_at = (
                ("done" if report is not None else "failed"),
                report,
                error,
                stack.clock.now(),
            )
        stack.hub.publish(
            tenant,
            "job",
            {"backtest": str(run_id), "status": "done" if report is not None else "failed"},
        )

    async def _replay(
        self, tenant: uuid.UUID, strategy_id: uuid.UUID, params: BacktestParams
    ) -> dict[str, Any]:
        main = self._stack
        async with main.db.session(tenant) as s:
            strategy = (
                await s.execute(select(Strategy).where(Strategy.id == strategy_id))
            ).scalar_one()
        cfg = StrategyConfig.parse(strategy.config)
        workdir = Path(tempfile.mkdtemp(prefix="hnyzon-replay-"))
        scratch = Database(f"sqlite+aiosqlite:///{(workdir / 'replay.sqlite3').as_posix()}")
        try:
            async with scratch.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            clock = FakeClock(params.start)
            history = HistoryProviders(main, clock).build()
            quiet = main.settings.model_copy(
                update={"telegram_chat_id": None, "smtp_host": None, "notify_email_to": None, "secret_key": None, "supervisors_enabled": False, "start_kill_switch_engaged": False}
            )  # fmt: skip
            llm = main.llm
            cache = None
            if params.use_cache:
                cache = CachedLLM(
                    main.llm,
                    main.db,
                    tenant,
                    clock,
                    main.ids,
                    model_ids={
                        "fast": main.settings.llm_model_fast,
                        "deep": main.settings.llm_model_deep,
                    },
                )
                llm = cache
            replay = build_stack(
                quiet, scratch, clock=clock, ids=SequentialIdGenerator(1_000_000), vault=main.vault, kv=InMemoryKV(clock), llm=llm, providers=history, archive=InMemoryArchive(),
                calibration_override=AlwaysOpenGate(),
            )  # fmt: skip
            await self._seed(replay, main, tenant, strategy, cfg, params)
            feed = ReplayFeed(clock, replay.master)
            replay.paper.set_feed(
                feed
            )  # the replay's paper broker reads the replay quote, not the data provider
            provider = replay.providers.get(cfg.data_venue)
            bars = await provider.ohlcv(
                strategy.instrument, strategy.timeframe, MAX_BARS, as_of=params.end
            )
            in_window = [
                b for b in bars if b.time >= params.start - timeframe_delta(strategy.timeframe)
            ]
            if not in_window:
                raise BacktestError(
                    "the data source has no bars in that window", missing_input="bars"
                )
            fire = self._signals(replay, tenant, strategy, params, in_window)
            reconciler = Reconciler(
                replay.exec_store,
                replay.brokers,
                replay.executor,
                OutcomeRecorder(scratch, clock, replay.ids),
                clock,
            )
            engine = ReplayEngine(
                db=scratch, clock=clock, tenant_id=tenant, strategy_id=strategy_id, instrument=strategy.instrument, timeframe=strategy.timeframe, bars=in_window, feed=feed,
                broker=replay.paper, fire=fire, dispatcher=replay.runtime.dispatcher, reconciler=reconciler,
                baselines=BaselineResolver(scratch, clock, provider, _spec_for(history)), cache_stats=cache.stats if cache else None,
            )  # fmt: skip
            result = await engine.run(params.start, params.end)
            out = result.as_dict()
            out["decisions_detail"] = [
                {"bar_time": d.bar_time.isoformat(), "take": d.take, "direction": d.direction, "confidence": d.confidence, "risk_action": d.risk_action, "executed": d.executed,
                 "r_multiple": None if d.r_multiple is None else str(d.r_multiple), "cached_judgment": d.cached_judgment, "block_reason": d.block_reason}
                for d in result.decisions[:MAX_SIGNALS]
            ]  # fmt: skip
            out["assumptions"] = [
                "The confidence gate is treated as open: every risk-approved signal is executed (there is no human to confirm).",
                "Fills use bar data plus the paper broker's spread and slippage; costs are the paper broker's defaults unless a venue model is configured.",
            ]
            out["window"] = {
                "start": params.start.isoformat(),
                "end": params.end.isoformat(),
                "bars": result.bars,
            }
            return out
        finally:
            await scratch.dispose()
            shutil.rmtree(workdir, ignore_errors=True)

    async def _seed(
        self,
        replay: Stack,
        main: Stack,
        tenant: uuid.UUID,
        strategy: Strategy,
        cfg: StrategyConfig,
        params: BacktestParams,
    ) -> None:
        """Copy what the pipeline needs into the scratch database: tenant, strategy (paper, auto), limits, bound skills, the rule."""
        now = replay.clock.now()
        async with replay.db.session(tenant) as s:
            s.add(m.Tenant(id=tenant, name="replay", created_at=now))
            await s.flush()
            config = cfg.model_dump(mode="json")
            config.update({"broker_key": "paper", "execution_mode": "auto"})
            config["budget"] = {
                **config.get("budget", {}),
                "max_llm_usd_per_day": params.max_llm_usd,
            }
            s.add(m.Strategy(id=strategy.id, tenant_id=tenant, name=strategy.name, instrument=strategy.instrument, timeframe=strategy.timeframe, trigger_mode=strategy.trigger_mode,
                             profile=strategy.profile, state=StrategyState.PAPER.value, config=config, created_at=now))  # fmt: skip
        limits = await main.limits.get(tenant)
        await replay.limits._save(
            tenant, TENANT_SCOPE, LimitsRecord(effective=limits.effective), now
        )
        for skill in await main.skills.bound_skills(tenant, strategy.id):
            try:
                await replay.skills.create(tenant, skill.doc.content, author="system:replay")
            except Exception:  # noqa: S112 - a skill that cannot be copied just means this replay runs without it (the report lists the skills used)
                continue
            await replay.skills.bind(
                tenant, strategy.id, skill.ref.slug, version=skill.ref.version, pinned=True
            )
        if cfg.rule:
            stored = await main.rules.get(tenant, cfg.rule)
            await replay.rules.add(tenant, stored.slug, stored.source, author="system:replay")

    def _signals(
        self,
        replay: Stack,
        tenant: uuid.UUID,
        strategy: Strategy,
        params: BacktestParams,
        bars: list[Any],
    ) -> Any:
        spec = params.signals
        tf = timeframe_delta(strategy.timeframe)
        if spec.kind == "rule":
            return rule_signals(replay.rule_runner, tenant, strategy.id)
        if spec.kind == "alerts":
            pairs = [(t, Side(direction)) for t, direction in spec.alerts]
        else:
            closes = [b.time + tf for b in bars if params.start <= b.time + tf <= params.end]
            pairs = [(t, Side(spec.direction)) for t in closes[:: spec.every_n_bars]][:MAX_SIGNALS]
        signals = [
            (t, NormalizedSignal(strategy_ref=str(strategy.id), instrument=strategy.instrument, timeframe=strategy.timeframe, direction=side, bar_time=t - tf, source=TriggerSource.WEBHOOK, raw={"replay": True}))
            for t, side in pairs
        ]  # fmt: skip
        return recorded_signals(replay.runtime.ingestor, tenant, signals)


_ = timedelta
