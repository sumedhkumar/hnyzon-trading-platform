"""A complete offline replay stack: historical bars, recorded alerts, cached fake LLM, the real pipeline/executor/paper broker."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.api.metrics import Metrics
from app.backtest.cache import CachedLLM
from app.backtest.replay import ClockGuardedProvider, ReplayEngine, ReplayFeed, recorded_signals
from app.core.clock import FakeClock, SequentialIdGenerator
from app.core.config import load_settings
from app.core.enums import CalibrationStatus, Side, TriggerSource
from app.core.instruments import InstrumentMaster
from app.core.models import Candle, InstrumentSpec
from app.core.models.ops import Tick
from app.data.providers.base import timeframe_delta
from app.execution.outcomes import OutcomeRecorder
from app.execution.reconciler import Reconciler
from app.llm.fake import FakeLLM
from app.pipeline.baseline import BaselineResolver
from app.platform.db import models as m
from app.platform.db.session import Database
from app.platform.vault_local import UnconfiguredVault
from app.triggers.normalize import NormalizedSignal
from app.triggers.runtime import TriggerRuntime, build_runtime
from tests.dbutil import migrate_up
from tests.pipe_rig import ANALYST_OK, STRATEGY, TENANT, PipeRig, judge_json

D = Decimal
ORIGIN = datetime(2025, 12, 29, 0, 0, tzinfo=UTC)
WEEK_START = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)  # Monday
WEEK_END = datetime(2026, 1, 9, 21, 0, tzinfo=UTC)  # Friday evening, before the forex close
MODELS = {"fast": "claude-sonnet-5-5", "deep": "claude-opus-5-5"}


def _noise(i: int, salt: str) -> float:
    return int.from_bytes(hashlib.sha256(f"{salt}:{i}".encode()).digest()[:4], "big") / 2**32 - 0.5


class ListProvider:
    """Deterministic M15 history for XAUUSD: a slow wave plus noise, served point-in-time from an in-memory list."""

    name = "list"
    execution_grade = True

    def __init__(self, days: int = 14, *, amplitude: float = 14.0) -> None:
        self.master = InstrumentMaster.from_yaml()
        self.bars: list[Candle] = []
        previous = D("2000.00")
        for i in range(days * 96):
            close = D(str(round(2000 + amplitude * math.sin(i / 70) + 2.0 * _noise(i, "c"), 2)))
            high = max(previous, close) + D(str(round(0.4 + abs(_noise(i, "h")), 2)))
            low = min(previous, close) - D(str(round(0.4 + abs(_noise(i, "l")), 2)))
            self.bars.append(
                Candle(
                    time=ORIGIN + timedelta(minutes=15 * i),
                    open=previous,
                    high=high,
                    low=low,
                    close=close,
                    volume=D(100),
                )
            )
            previous = close  # fmt: skip

    def override(
        self, start: datetime, closes: Sequence[Decimal], *, spread: Decimal = D("0.6")
    ) -> None:
        """Replace consecutive bars from ``start`` with the given closes (each bar spans previous close -> close +/- spread)."""
        index = next(i for i, b in enumerate(self.bars) if b.time == start)
        previous = self.bars[index - 1].close
        for offset, close in enumerate(closes):
            high, low = max(previous, close) + spread, min(previous, close) - spread
            self.bars[index + offset] = Candle(
                time=self.bars[index + offset].time,
                open=previous,
                high=high,
                low=low,
                close=close,
                volume=D(100),
            )
            previous = close  # fmt: skip

    async def ohlcv(
        self, symbol: str, timeframe: str, n: int, *, as_of: datetime | None = None
    ) -> list[Candle]:
        limit = as_of or WEEK_END
        step = timeframe_delta(timeframe)
        done = [b for b in self.bars if b.time + step <= limit]
        return done[-n:]

    async def tick(self, symbol: str, *, as_of: datetime | None = None) -> Tick:
        limit = as_of or WEEK_END
        last = [b for b in self.bars if b.time + timedelta(minutes=15) <= limit][-1]
        return Tick(instrument="XAUUSD", bid=last.close, ask=last.close + D("0.04"), time=limit)

    async def instrument_spec(self, symbol: str) -> InstrumentSpec:
        return self.master.resolve("XAUUSD", self.master.venues_for("XAUUSD")[0])


def answers(*, offset: int = 0) -> Callable[[Any], str]:
    """A 'model' whose confidence changes on every call - so only a cache can make two replays agree."""
    state = {"n": offset}

    def reply(request: Any) -> str:
        if request.agent != "judge":
            return ANALYST_OK
        state["n"] += 1
        return judge_json(confidence=60 + state["n"] * 7 % 35, direction="buy")

    return reply


async def fresh_db(root: Path, name: str) -> Database:
    url = f"sqlite+aiosqlite:///{(root / f'{name}.sqlite3').as_posix()}"
    await migrate_up(url)
    return Database(url)


async def seed_cache_tenant(db: Database, clock: FakeClock) -> None:
    async with db.session(TENANT) as s:
        s.add(m.Tenant(id=TENANT, name="cache", created_at=clock.now()))


class Replay:
    """One replay run in its own scratch database; the LLM cache lives in a database shared between runs."""

    def __init__(
        self, db: Database, cache_db: Database, inner: FakeLLM | None = None, *, strict: bool = False, provider: ListProvider | None = None,
        signal_days: int = 5, signal_hours: tuple[int, ...] = (8, 12, 16), directions: tuple[Side, ...] = (Side.BUY,), guard: Callable[[Any, FakeClock], Any] | None = None,
        fee_fn: Any = None,
    ) -> None:  # fmt: skip
        self.db, self.cache_db = db, cache_db
        self.clock = FakeClock(WEEK_START)
        self.raw = provider or ListProvider()
        self.inner = inner or FakeLLM(
            answers(), model_fast=MODELS["fast"], model_deep=MODELS["deep"]
        )
        self.cached = CachedLLM(
            self.inner,
            cache_db,
            TENANT,
            self.clock,
            SequentialIdGenerator(900_000),
            model_ids=MODELS,
            strict=strict,
        )
        self.guarded = (guard or ClockGuardedProvider)(self.raw, self.clock)
        self.feed = ReplayFeed(self.clock)
        self.rig = PipeRig(
            db, self.clock, llm=self.cached, feed=self.feed, provider=self.guarded, fee_fn=fee_fn
        )
        self.signal_days, self.signal_hours, self.directions = signal_days, signal_hours, directions

    async def setup(self) -> Replay:
        self.clock.set(WEEK_START)
        await self.rig.setup(config={"broker_key": "paper-1", "execution_mode": "auto"})
        self.rig.calibration.value = CalibrationStatus.CALIBRATED
        settings = load_settings(single_tenant=True, unknown_resolve_delay_seconds=0)
        self.runtime: TriggerRuntime = build_runtime(
            settings, self.db, Metrics().registry, clock=self.clock, ids=SequentialIdGenerator(700_000), vault=UnconfiguredVault(), processor=self.rig.pipeline
        )  # fmt: skip
        return self

    def signals(self) -> list[tuple[datetime, NormalizedSignal]]:
        out = []
        for day in range(self.signal_days):
            for n, hour in enumerate(self.signal_hours):
                at = WEEK_START + timedelta(days=day, hours=hour)
                side = self.directions[(day + n) % len(self.directions)]
                out.append((at, NormalizedSignal(strategy_ref=str(STRATEGY), instrument="XAUUSD", timeframe="M15", direction=side,
                                                 bar_time=at - timedelta(minutes=15), source=TriggerSource.WEBHOOK, raw={"replay": True})))  # fmt: skip
        return out

    def engine(self, fire: Any = None) -> ReplayEngine:
        rig = self.rig
        reconciler = Reconciler(
            rig.store,
            rig.registry,
            rig.executor,
            OutcomeRecorder(self.db, self.clock, rig.ids),
            self.clock,
        )
        baselines = BaselineResolver(
            self.db, self.clock, self.guarded, self.guarded.instrument_spec
        )
        return ReplayEngine(
            db=self.db, clock=self.clock, tenant_id=TENANT, strategy_id=STRATEGY, instrument="XAUUSD", timeframe="M15",
            bars=[b for b in self.raw.bars if WEEK_START - timedelta(minutes=15) <= b.time <= WEEK_END], feed=self.feed, broker=rig.broker,
            fire=fire or recorded_signals(self.runtime.ingestor, TENANT, self.signals()), dispatcher=self.runtime.dispatcher, reconciler=reconciler,
            baselines=baselines, cache_stats=self.cached.stats,
        )  # fmt: skip

    async def run(self, end: datetime = WEEK_END, *, fire: Any = None) -> Any:
        return await self.engine(fire).run(WEEK_START, end)


_ = json
