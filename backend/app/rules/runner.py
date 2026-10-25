"""Runs a strategy's sandboxed rule on bar close and feeds a signal into the SAME trigger engine as every other source.

A rule signal is just another ``NormalizedSignal`` (source ``rule``): it is deduplicated by (strategy, instrument, direction,
bar), budgeted, queued, judged by the AI (or passed through in rules_only mode) and risk-checked like a TradingView alert.
One evaluation per completed bar per strategy; a failing rule is recorded and never retried within the same bar.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import select

from app.core.enums import Side, TriggerSource, Venue
from app.core.errors import ConfigError
from app.core.logging import get_logger
from app.core.strategy_config import StrategyConfig
from app.data.errors import DataError
from app.data.snapshot import SnapshotBuilder
from app.platform.db.models import Strategy
from app.platform.db.session import Database
from app.platform.kv import KeyValueStore
from app.rules.repository import RuleError, RuleRepository
from app.rules.sandbox import RuleSandbox, bar_close_time
from app.triggers.ingest import IngestResult, TriggerIngestor
from app.triggers.normalize import NormalizedSignal

log = get_logger(__name__)
MARKER_TTL = 7 * 24 * 3600.0
Status = Literal["no_rule", "no_data", "no_new_bar", "no_signal", "signalled", "error"]


@dataclass(frozen=True)
class RuleRun:
    status: Status
    detail: str = ""
    ingest: IngestResult | None = None


class RuleRunner:
    def __init__(
        self,
        db: Database,
        rules: RuleRepository,
        sandbox: RuleSandbox,
        snapshot_builder: Callable[[Venue], SnapshotBuilder],
        ingestor: TriggerIngestor,
        kv: KeyValueStore,
    ) -> None:
        self._db, self._rules, self._sandbox = db, rules, sandbox
        self._builder, self._ingestor, self._kv = snapshot_builder, ingestor, kv

    async def run_strategy(self, tenant_id: uuid.UUID, strategy_id: uuid.UUID) -> RuleRun:
        async with self._db.session(tenant_id) as s:
            strategy = (
                await s.execute(select(Strategy).where(Strategy.id == strategy_id))
            ).scalar_one_or_none()
        if strategy is None:
            return RuleRun("error", "unknown strategy")
        try:
            cfg = StrategyConfig.parse(strategy.config)
        except ConfigError as exc:
            return RuleRun("error", exc.message)
        if cfg.rule is None:
            return RuleRun("no_rule")
        try:
            snapshot = await self._snapshot(cfg.data_venue).build(
                strategy.instrument, strategy.timeframe
            )
        except DataError as exc:
            return RuleRun("no_data", exc.missing_input or exc.code)
        bar_close = bar_close_time(snapshot)
        marker = f"rule:{strategy_id}:{bar_close.isoformat()}"
        if not await self._kv.set_if_absent(marker, "1", ttl=MARKER_TTL):
            return RuleRun("no_new_bar")
        try:
            stored = await self._rules.get(tenant_id, cfg.rule)
        except RuleError as exc:
            return RuleRun("error", exc.message)
        result = await self._sandbox.run(stored.source, snapshot)
        if not result.ok:
            log.warning(
                "rule_failed", strategy=str(strategy_id), rule=stored.slug, error=result.error
            )
            return RuleRun("error", f"{stored.slug}@{stored.version}: {result.error}")
        if result.signal is None:
            return RuleRun("no_signal", f"{stored.slug}@{stored.version}")
        ingest = await self._ingestor.ingest(
            tenant_id,
            NormalizedSignal(
                strategy_ref=str(strategy_id), instrument=strategy.instrument, timeframe=strategy.timeframe,
                direction=Side(result.signal.direction), bar_time=bar_close, source=TriggerSource.RULE,
                raw={"rule": stored.slug, "version": stored.version, "reason": result.signal.reason},
            ),
        )  # fmt: skip
        return RuleRun(
            "signalled", f"{stored.slug}@{stored.version}: {result.signal.reason}", ingest
        )

    def _snapshot(self, venue: Venue) -> SnapshotBuilder:
        return self._builder(venue)
