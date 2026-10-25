"""Open-position management (FR-M7-10): partial profit at +1R, break-even, ATR trailing stop.

``plan_management`` is pure. Its invariants (property-tested):

* a stop is only ever moved TOWARD the market, never loosened;
* a stop is never placed on the wrong side of the current price;
* a partial close always leaves at least ``min_qty`` open and respects the lot step;
* each one-shot step (partial, break-even) happens at most once per position (flags in ``mgmt_state``).

``PositionManager.run_once`` applies the plan through the Executor, so every change is an audited order-path
operation. Risk-reducing actions stay allowed while the kill switch is engaged.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from app.brokers.registry import BrokerHandle, BrokerRegistry
from app.core.enums import Side
from app.core.interfaces import Clock
from app.core.logging import get_logger
from app.core.models import InstrumentSpec
from app.execution.executor import Executor
from app.execution.store import ExecutionStore
from app.platform.db.models import PositionRecord
from app.risk.sizing import ceil_to, floor_to

log = get_logger(__name__)
D = Decimal
ZERO = D(0)
ATRProvider = Callable[[str], Awaitable[Decimal | None]]
Alert = Callable[[str], Awaitable[None]]


@dataclass(frozen=True)
class ManagementConfig:
    partial_at_r: Decimal | None = D(1)  # None disables
    partial_fraction: Decimal = D("0.5")
    break_even_at_r: Decimal | None = D(1)  # None disables
    break_even_buffer_ticks: int = 2  # BE stop sits this many ticks past entry so costs are covered
    trail_atr_mult: Decimal | None = None  # None disables
    trail_start_r: Decimal = D("1.5")

    def __post_init__(self) -> None:
        if not (ZERO < self.partial_fraction < 1):
            raise ValueError("partial_fraction must be in (0, 1)")
        if self.break_even_buffer_ticks < 0:
            raise ValueError("break_even_buffer_ticks cannot be negative")
        for name in ("partial_at_r", "break_even_at_r", "trail_atr_mult"):
            v = getattr(self, name)
            if v is not None and v <= 0:
                raise ValueError(f"{name} must be positive")


@dataclass(frozen=True)
class PositionState:
    side: Side
    qty: Decimal
    entry: Decimal
    sl: Decimal | None
    initial_sl: Decimal
    price: Decimal  # the price the position would be closed at right now (bid for longs, ask for shorts)
    mgmt: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ManagementPlan:
    reduce_qty: Decimal | None = None
    new_sl: Decimal | None = None
    flags: dict[str, Any] = field(default_factory=dict)  # merged into mgmt_state when applied
    notes: tuple[str, ...] = ()

    @property
    def empty(self) -> bool:
        return self.reduce_qty is None and self.new_sl is None and not self.flags


def profit_r(state: PositionState) -> Decimal | None:
    risk = abs(state.entry - state.initial_sl)
    if risk <= 0:
        return None
    move = state.price - state.entry if state.side is Side.BUY else state.entry - state.price
    return move / risk


def _tighter(side: Side, candidate: Decimal, current: Decimal | None) -> bool:
    if current is None:
        return True
    return candidate > current if side is Side.BUY else candidate < current


def _on_safe_side(side: Side, sl: Decimal, price: Decimal, spec: InstrumentSpec) -> bool:
    gap = spec.tick_size
    return sl <= price - gap if side is Side.BUY else sl >= price + gap


def plan_management(
    state: PositionState, cfg: ManagementConfig, spec: InstrumentSpec, atr: Decimal | None
) -> ManagementPlan:
    r = profit_r(state)
    if r is None:
        return ManagementPlan(notes=("no_risk_distance",))
    side, tick = state.side, spec.tick_size
    flags: dict[str, Any] = {}
    notes: list[str] = []
    reduce_qty: Decimal | None = None
    sl: Decimal | None = state.sl

    # 1) partial profit (one-shot)
    if cfg.partial_at_r is not None and not state.mgmt.get("partial") and r >= cfg.partial_at_r:
        qty = floor_to(state.qty * cfg.partial_fraction, spec.lot_step)
        if qty >= spec.min_qty and state.qty - qty >= spec.min_qty:
            reduce_qty = qty
            flags["partial"] = "done"
        else:
            flags["partial"] = "skipped_min_qty"
            notes.append("partial_skipped: position too small to split")

    # 2) break-even (one-shot)
    if (
        cfg.break_even_at_r is not None
        and not state.mgmt.get("break_even")
        and r >= cfg.break_even_at_r
    ):
        buffer = tick * cfg.break_even_buffer_ticks
        target = state.entry + buffer if side is Side.BUY else state.entry - buffer
        target = floor_to(target, tick) if side is Side.BUY else ceil_to(target, tick)
        if not _tighter(side, target, sl):
            flags["break_even"] = "already_tighter"
        elif _on_safe_side(side, target, state.price, spec):
            sl = target
            flags["break_even"] = "done"
        else:
            notes.append("break_even_deferred: price too close to entry for a valid stop")

    # 3) ATR trailing (continuous ratchet)
    if cfg.trail_atr_mult is not None and atr is not None and atr > 0 and r >= cfg.trail_start_r:
        distance = atr * cfg.trail_atr_mult
        raw = state.price - distance if side is Side.BUY else state.price + distance
        candidate = floor_to(raw, tick) if side is Side.BUY else ceil_to(raw, tick)
        if _tighter(side, candidate, sl) and _on_safe_side(side, candidate, state.price, spec):
            sl = candidate
            flags["trailing"] = "active"

    new_sl = sl if sl is not None and sl != state.sl else None
    return ManagementPlan(reduce_qty, new_sl, flags, tuple(notes))


@dataclass
class ManagementReport:
    managed: int = 0
    reduced: list[str] = field(default_factory=list)
    stops_moved: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)


class PositionManager:
    def __init__(
        self,
        store: ExecutionStore,
        executor: Executor,
        registry: BrokerRegistry,
        clock: Clock,
        *,
        config: ManagementConfig | None = None,
        atr: ATRProvider | None = None,
        alert: Alert | None = None,
        max_quote_age_seconds: float = 30.0,
    ) -> None:
        self._store, self._executor, self._registry, self._clock = store, executor, registry, clock
        self._cfg = config or ManagementConfig()
        self._atr, self._alert, self._max_age = atr, alert, max_quote_age_seconds

    async def run_once(self, tenant_id: uuid.UUID) -> ManagementReport:
        report = ManagementReport()
        by_venue = {h.venue.value: h for h in self._registry.all()}
        for rec in await self._store.open_positions(tenant_id):
            handle = by_venue.get(rec.venue)
            if handle is None or not rec.venue_position_id or rec.sl is None:
                continue
            pid = rec.venue_position_id
            try:
                await self._manage(tenant_id, handle, rec, report)
            except Exception as exc:
                report.failed.append((pid, type(exc).__name__))
                log.error("position_management_failed", position=pid, exc_type=type(exc).__name__)
                if self._alert is not None:
                    await self._alert(f"position management failed for {rec.instrument} {pid}")
        return report

    async def _manage(
        self,
        tenant_id: uuid.UUID,
        handle: BrokerHandle,
        rec: PositionRecord,
        report: ManagementReport,
    ) -> None:
        pid = rec.venue_position_id or ""
        mgmt = dict(rec.mgmt_state or {})
        stop = rec.sl
        assert stop is not None  # run_once skips positions without a stop
        if (
            "initial_sl" not in mgmt
        ):  # first sight: remember the stop the risk engine approved (R = 1)
            mgmt["initial_sl"] = format(stop.normalize(), "f")  # same text on SQLite and Postgres
            await self._store.update_position(tenant_id, rec.id, mgmt_state=mgmt)
        side = Side(rec.side)
        quote = await handle.broker.quote(rec.instrument)
        if (self._clock.now() - quote.time).total_seconds() > self._max_age:
            report.skipped.append((pid, "stale_quote"))
            return
        spec = await handle.broker.instrument_spec(rec.instrument)
        atr = await self._atr(rec.instrument) if self._atr is not None else None
        state = PositionState(
            side, rec.qty, rec.entry_price, stop, D(mgmt["initial_sl"]),
            quote.bid if side is Side.BUY else quote.ask, mgmt,
        )  # fmt: skip
        plan = plan_management(state, self._cfg, spec, atr)
        report.managed += 1
        if plan.empty:
            return
        if plan.reduce_qty is not None:
            await self._executor.reduce_position(
                tenant_id, handle.key, pid, plan.reduce_qty, actor="system:position-manager"
            )
            report.reduced.append(pid)
            # persist the one-shot flag NOW: if the stop move below fails we must never split twice
            await self._store.update_position(
                tenant_id, rec.id, mgmt_state={**mgmt, "partial": plan.flags["partial"]}
            )
        if plan.new_sl is not None:
            await self._executor.modify_stops(
                tenant_id, handle.key, pid, plan.new_sl, rec.tp, actor="system:position-manager"
            )
            report.stops_moved.append(pid)
        # every non-empty plan carries at least one flag (partial / break_even / trailing)
        await self._store.update_position(tenant_id, rec.id, mgmt_state={**mgmt, **plan.flags})
