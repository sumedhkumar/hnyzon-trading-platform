"""Chart-polling trigger source (FR-M2-08): for users without TradingView webhooks.

Reads indicator values through the ``ChartBridge`` (FR-M1-08) on a schedule and fires a trigger when a
rule fires: an indicator crossing another, or crossing a fixed level. Disabled unless explicitly
configured. Edge-triggered: it fires on the CROSS, not while the condition merely holds, and the
fire is stamped with the bar time so repeated polls of one bar dedupe (30 polls -> one event).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

from app.core.enums import Side, TriggerSource
from app.core.instruments import InstrumentMaster
from app.core.interfaces import Clock
from app.core.logging import get_logger
from app.data.chart import ChartBridge
from app.triggers.ingest import IngestResult, TriggerIngestor
from app.triggers.normalize import normalize_scheduled

log = get_logger(__name__)
Operator = Literal["cross_above", "cross_below"]


@dataclass(frozen=True)
class PollRule:
    rule_id: str
    tenant_id: uuid.UUID
    strategy_ref: str
    instrument: str
    timeframe: str
    left: str  # indicator name as reported by the bridge, e.g. "EMA 20"
    op: Operator
    right: str | Decimal  # another indicator name, or a fixed level
    direction: Side | None = None  # defaults: cross_above -> buy, cross_below -> sell

    def resolved_direction(self) -> Side:
        return self.direction or (Side.BUY if self.op == "cross_above" else Side.SELL)


def crossed(
    op: Operator, prev_left: Decimal, prev_right: Decimal, left: Decimal, right: Decimal
) -> bool:
    if op == "cross_above":
        return prev_left <= prev_right and left > right
    return prev_left >= prev_right and left < right


class ChartPoller:
    def __init__(
        self,
        bridge: ChartBridge,
        ingestor: TriggerIngestor,
        master: InstrumentMaster,
        clock: Clock,
        *,
        enabled: bool = False,
    ) -> None:
        self._bridge, self._ingestor, self._master, self._clock = bridge, ingestor, master, clock
        self.enabled = enabled
        self._rules: dict[str, PollRule] = {}
        self._last: dict[str, tuple[Decimal, Decimal]] = {}

    def add_rule(self, rule: PollRule) -> None:
        self._master.normalize(rule.instrument)
        self._rules[rule.rule_id] = rule

    def remove_rule(self, rule_id: str) -> None:
        self._rules.pop(rule_id, None)
        self._last.pop(rule_id, None)

    async def poll_once(self) -> list[IngestResult]:
        if not self.enabled:
            return []
        results: list[IngestResult] = []
        for rule in list(self._rules.values()):
            result = await self._poll_rule(rule)
            if result is not None:
                results.append(result)
        return results

    async def _poll_rule(self, rule: PollRule) -> IngestResult | None:
        ctx = await self._bridge.capture(rule.instrument, rule.timeframe)
        if not ctx.available:
            log.warning("chart_poll_unavailable", rule=rule.rule_id, note=ctx.note)
            return None  # no data => no trigger (and no state change)
        values = {i.name: i.value for i in ctx.indicator_values}
        left = values.get(rule.left)
        right = rule.right if isinstance(rule.right, Decimal) else values.get(rule.right)
        if left is None or right is None:
            log.warning("chart_poll_missing_indicator", rule=rule.rule_id, have=sorted(values))
            return None
        previous = self._last.get(rule.rule_id)
        self._last[rule.rule_id] = (left, right)
        if previous is None or not crossed(rule.op, previous[0], previous[1], left, right):
            return None
        signal = normalize_scheduled(
            rule.strategy_ref, rule.instrument, rule.timeframe, self._clock.now(), self._master,
            source=TriggerSource.RULE, direction=rule.resolved_direction(),
            raw={"origin": "chart_poll", "rule": rule.rule_id, "left": str(left), "right": str(right)},
        )  # fmt: skip
        return await self._ingestor.ingest(rule.tenant_id, signal)


def describe(rule: PollRule) -> str:
    return f"{rule.left} {rule.op.replace('_', ' ')} {rule.right}"


def stamp(ts: datetime) -> str:
    return ts.isoformat()
