"""The ONLY path from a RiskDecision to a venue order (FR-M7-03/04/05/06/07, principle 7).

Guarantees (each proven by tests):
* single call site: every broker order method (place_order, cancel, modify_stops, reduce_position,
  close_position, close_tagged) is called from THIS module only (grep test);
* nothing is sent without a risk decision that approved it, passed the shadow gate, was confirmed by a
  human when required, and cleared pre-flight (environment, account identity, kill switch, quote age and
  price drift, broker health);
* idempotent: one decision => one idempotency key => at most one venue order, even across retries/crashes;
* an unknown outcome (timeout / lost reply) is reconciled by client order id BEFORE anything is retried.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from app.brokers.errors import (
    BrokerError,
    BrokerRejected,
    BrokerUnavailable,
    human_message,
)
from app.brokers.registry import BrokerHandle, BrokerRegistry
from app.core.config import Settings
from app.core.enums import Environment, OrderState, RiskAction, Side, TriggerMode
from app.core.interfaces import Clock, IdGenerator, LiveGate
from app.core.logging import get_logger
from app.core.models import Order, OrderIntent, RiskDecision
from app.core.tags import idempotency_key_for, strategy_tag, venue_client_id
from app.execution.killswitch_store import KillSwitchStore
from app.execution.store import ExecutionStore
from app.platform import audit
from app.risk.killswitch import CloseSummary, summarize_close
from app.triggers.dispatcher import ExecutionForbiddenError, ExecutionGate

log = get_logger(__name__)
Status = Literal["executed", "duplicate", "blocked", "rejected", "unknown_pending"]
Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class ExecutionRequest:
    tenant_id: uuid.UUID
    strategy_id: uuid.UUID
    decision_id: uuid.UUID
    broker_key: str
    instrument: str
    side: Side
    mode: TriggerMode
    risk: RiskDecision
    live_authorized: bool = (
        False  # strategy promoted + tenant flag + region flag (Module 8 computes it)
    )
    confirmed_by: str | None = None  # human who clicked "execute" when risk.requires_manual_confirm


@dataclass(frozen=True)
class ExecutionResult:
    status: Status
    message: str
    reasons: tuple[str, ...] = ()
    intent_id: uuid.UUID | None = None
    order: Order | None = None
    attempts: int = 0


@dataclass(frozen=True)
class SweepResult:
    summary: CloseSummary
    elapsed_seconds: float
    brokers_failed: tuple[str, ...] = field(default=())


class Executor:
    def __init__(
        self,
        store: ExecutionStore,
        registry: BrokerRegistry,
        kill_switches: KillSwitchStore,
        settings: Settings,
        clock: Clock,
        ids: IdGenerator,
        *,
        sleep: Sleep = asyncio.sleep,
        live_gate: LiveGate | None = None,
    ) -> None:
        self._gate = live_gate
        self._store, self._registry, self._ks = store, registry, kill_switches
        self._settings, self._clock, self._ids, self._sleep = settings, clock, ids, sleep

    # ---- pre-flight (FR-M7-05) ------------------------------------------------------------------
    def _static_checks(self, req: ExecutionRequest, handle: BrokerHandle) -> list[str]:
        problems: list[str] = []
        try:
            ExecutionGate.check(req.mode, req.decision_id)
        except ExecutionForbiddenError:
            problems.append(f"shadow_mode: trigger mode '{req.mode.value}' may never place orders")
        risk = req.risk
        if risk.action is RiskAction.VETO or risk.size <= 0 or risk.sl is None:
            problems.append("risk_not_approved: the risk engine did not approve this trade")
        if risk.requires_manual_confirm and not req.confirmed_by:
            problems.append("needs_confirmation: a human must confirm this order")
        if handle.environment is Environment.LIVE and not (
            self._settings.live_execution_enabled and req.live_authorized
        ):
            problems.append("live_not_authorized: live execution is not enabled for this strategy")
        return problems

    async def _live_checks(self, req: ExecutionRequest, handle: BrokerHandle) -> list[str]:
        problems: list[str] = []
        ks = await self._ks.effective(req.tenant_id, req.strategy_id)
        if ks.engaged:
            problems.append(f"kill_switch: engaged by {ks.engaged_by} ({ks.reason})")
        if handle.environment is Environment.LIVE and self._gate is not None:
            try:
                blockers = await self._gate.live_blockers(req.tenant_id, handle.venue.value)
            except Exception:  # an unreadable compliance state blocks (fail closed)
                blockers = ["the compliance state could not be read"]
            problems.extend(f"compliance: {reason}" for reason in blockers)
        try:
            account = await handle.broker.account()
            if account.account_ref != handle.account_ref:
                problems.append(
                    "account_identity_mismatch: the broker reports a different account than the one linked"
                )
            if account.environment is not handle.environment:
                problems.append(
                    "environment_mismatch: broker account environment differs from the linked one"
                )
            health = await handle.broker.healthcheck()
            if not health.ok:
                problems.append(f"broker_unhealthy: {health.detail or 'healthcheck failed'}")
            quote = await handle.broker.quote(req.instrument)
        except BrokerError as exc:
            problems.append(f"broker_error: {human_message(exc)}")
            return problems
        except Exception as exc:  # any unreadable input blocks (fail closed)
            problems.append(f"broker_error: {type(exc).__name__}")
            return problems
        age = (self._clock.now() - quote.time).total_seconds()
        if age > self._settings.max_quote_age_seconds:
            problems.append(
                f"stale_quote: quote is {int(age)}s old (max {self._settings.max_quote_age_seconds}s)"
            )
        risk = req.risk
        if risk.entry_price is not None and risk.sl is not None:
            stop_distance = abs(risk.entry_price - risk.sl)
            market = quote.ask if req.side is Side.BUY else quote.bid
            drift = abs(market - risk.entry_price)
            limit = stop_distance * self._settings.max_price_drift_fraction
            if drift > limit:
                problems.append(
                    f"price_moved: market {market} is {drift} from the signal price (limit {limit})"
                )
        return problems

    # ---- execute --------------------------------------------------------------------------------
    async def execute(self, req: ExecutionRequest) -> ExecutionResult:
        try:
            handle = self._registry.get(req.broker_key)
        except BrokerError as exc:
            return ExecutionResult(
                "blocked", human_message(exc), (f"unknown_broker: {req.broker_key}",)
            )
        key = idempotency_key_for(req.decision_id)
        existing = await self._store.intent_by_key(req.tenant_id, key)
        if existing is not None:  # one decision => at most one order, whatever the caller does
            current = await self._store.current(req.tenant_id, existing.id)
            return ExecutionResult(
                "duplicate", "this decision was already executed; no new order was sent",
                intent_id=existing.id, attempts=0,
                reasons=(f"state={current.state.value}" if current else "state=unknown",),
            )  # fmt: skip
        problems = self._static_checks(req, handle)
        if not problems:  # only talk to the broker once the cheap local checks pass
            problems = await self._live_checks(req, handle)
        if problems:
            await self._audit(req, "execution.blocked", {"reasons": problems})
            return ExecutionResult(
                "blocked",
                "order blocked by pre-flight: " + problems[0].split(":")[0],
                tuple(problems),
            )

        risk = req.risk
        assert risk.sl is not None
        intent = OrderIntent(
            id=self._ids.new_id(), tenant_id=req.tenant_id, strategy_id=req.strategy_id, decision_id=req.decision_id,
            idempotency_key=key, instrument=req.instrument, venue=handle.venue, environment=handle.environment,
            side=req.side, qty=risk.size, sl=risk.sl, tp=risk.tp, tags=(strategy_tag(req.strategy_id),),
        )  # fmt: skip
        if not await self._store.create_intent(
            intent
        ):  # lost a race with a concurrent identical request
            return ExecutionResult(
                "duplicate", "a concurrent request already created this order", intent_id=intent.id
            )
        await self._store.record_state(req.tenant_id, intent.id, OrderState.SENT)
        result = await self._send(req, handle, intent)
        await self._audit(
            req, f"execution.{result.status}", {"intent": str(intent.id), "message": result.message}
        )
        return result

    async def _send(
        self, req: ExecutionRequest, handle: BrokerHandle, intent: OrderIntent
    ) -> ExecutionResult:
        tid = req.tenant_id
        try:
            order = await asyncio.wait_for(
                handle.broker.place_order(intent), self._settings.order_timeout_seconds
            )
        except BrokerRejected as exc:
            await self._store.record_state(
                tid, intent.id, OrderState.REJECTED, reject_reason=exc.reason
            )
            return ExecutionResult("rejected", exc.human(), (exc.reason,), intent.id)
        except (
            BrokerUnavailable
        ) as exc:  # definitely never reached the venue: safe to treat as not placed
            await self._store.record_state(
                tid, intent.id, OrderState.REJECTED, reject_reason="broker_unavailable"
            )
            return ExecutionResult(
                "rejected", human_message(exc), ("broker_unavailable",), intent.id
            )
        except (
            Exception
        ) as exc:  # timeout, dropped connection, anything else: the outcome is UNKNOWN
            log.warning("order_outcome_unknown", intent=str(intent.id), exc_type=type(exc).__name__)
            await self._store.record_state(tid, intent.id, OrderState.UNKNOWN)
            return await self._resolve_unknown(req, handle, intent)
        return await self._adopt(
            handle, req.strategy_id, intent, order, req.risk.risk_amount, "executed"
        )

    async def _resolve_unknown(
        self, req: ExecutionRequest, handle: BrokerHandle, intent: OrderIntent
    ) -> ExecutionResult:
        """Reconcile by client order id; NEVER re-send (FR-M7-04)."""
        client_id = venue_client_id(intent.idempotency_key, handle.venue.value, intent.strategy_id)
        lookups_failed = 0
        for attempt in range(1, self._settings.unknown_resolve_attempts + 1):
            try:
                found = await asyncio.wait_for(
                    handle.broker.order_by_client_id(client_id),
                    self._settings.order_timeout_seconds,
                )
            except Exception:
                lookups_failed += 1
                await self._sleep(self._settings.unknown_resolve_delay_seconds)
                continue
            if found is not None:
                return await self._adopt(
                    handle,
                    req.strategy_id,
                    intent,
                    found,
                    req.risk.risk_amount,
                    "executed",
                    attempts=attempt,
                )
            # the venue answered and has no such order: provably not placed
            await self._store.record_state(
                req.tenant_id, intent.id, OrderState.REJECTED, reject_reason="not_found_at_venue"
            )
            return ExecutionResult(
                "rejected", "the order never reached the broker (confirmed by lookup); nothing was placed",
                ("not_found_at_venue",), intent.id, attempts=attempt,
            )  # fmt: skip
        return ExecutionResult(
            "unknown_pending", "the broker did not confirm the order; the reconciler will resolve it. Do NOT re-send.",
            (f"lookup_failed x{lookups_failed}",), intent.id, attempts=self._settings.unknown_resolve_attempts,
        )  # fmt: skip

    async def _adopt(
        self, handle: BrokerHandle, strategy_id: uuid.UUID, intent: OrderIntent, order: Order,
        risk_amount: Decimal | None, status: Status, attempts: int = 1,
    ) -> ExecutionResult:  # fmt: skip
        """Persist what the venue says: lifecycle event, fill, position (shared by execute and reconcile)."""
        tid = intent.tenant_id
        known = (
            OrderState.ACKED,
            OrderState.PARTIAL,
            OrderState.FILLED,
            OrderState.CANCELLED,
            OrderState.REJECTED,
        )
        state = order.state if order.state in known else OrderState.ACKED
        current = await self._store.current(tid, intent.id)
        if (
            current is None
            or current.state is not state
            or (state is OrderState.PARTIAL and order.filled_qty != current.filled_qty)
        ):
            await self._store.record_state(
                tid, intent.id, state, venue_order_id=order.venue_order_id, filled_qty=order.filled_qty,
                reject_reason=order.reject_reason,
            )  # fmt: skip
        if order.filled_qty > 0 and order.avg_fill_price is not None:
            already = await self._store.fills_total(tid, intent.id)
            if order.filled_qty > already:
                await self._store.record_fill(
                    tid,
                    intent.id,
                    order.avg_fill_price,
                    order.filled_qty - already,
                    Decimal(0),
                    self._clock.now(),
                )
            if risk_amount is None:
                risk_amount = await self._risk_amount(handle, intent, order.avg_fill_price)
            await self._store.open_position(
                order, intent, tag=strategy_tag(strategy_id), risk_amount=risk_amount
            )
        if state is OrderState.REJECTED:
            return ExecutionResult(
                "rejected",
                order.reject_reason or "rejected by the venue",
                (order.reject_reason or "rejected",),
                intent.id,
                order,
                attempts,
            )
        return ExecutionResult(
            status, f"order {state.value} at the broker", (), intent.id, order, attempts
        )

    async def _risk_amount(
        self, handle: BrokerHandle, intent: OrderIntent, entry: Decimal
    ) -> Decimal | None:
        """Money at risk at the stop, recomputed from the venue spec when the original decision is not at hand."""
        try:
            spec = await handle.broker.instrument_spec(intent.instrument)
        except Exception:
            return None
        return abs(entry - intent.sl) / spec.tick_size * spec.tick_value * intent.qty

    async def reconcile_order(
        self, tenant_id: uuid.UUID, broker_key: str, intent_id: uuid.UUID
    ) -> ExecutionResult:
        """Resolve an UNKNOWN / open order against the venue (called by the reconciler; never re-sends)."""
        handle = self._registry.get(broker_key)
        intent = await self._store.get_intent(tenant_id, intent_id)
        if intent is None:
            return ExecutionResult("blocked", "unknown intent", ("unknown_intent",), intent_id)
        found = await handle.broker.order_by_client_id(
            venue_client_id(intent.idempotency_key, handle.venue.value, intent.strategy_id)
        )
        current = await self._store.current(tenant_id, intent_id)
        if found is None:
            if current is not None and current.state is OrderState.UNKNOWN:
                await self._store.record_state(
                    tenant_id, intent_id, OrderState.REJECTED, reject_reason="not_found_at_venue"
                )
                return ExecutionResult(
                    "rejected", "confirmed absent at the venue", ("not_found_at_venue",), intent_id
                )
            return ExecutionResult(
                "unknown_pending", "order not visible at the venue", ("not_visible",), intent_id
            )
        return await self._adopt(handle, intent.strategy_id, intent, found, None, "executed")

    # ---- other order-affecting operations (all go through this module) ---------------------------
    async def emergency_close(
        self,
        tenant_id: uuid.UUID,
        *,
        reason: str,
        actor: str,
        broker_keys: list[str] | None = None,
        scope: str = "tenant",
    ) -> SweepResult:
        """Kill switch (FR-M6-13): engage first (blocks new entries instantly), then close ONLY system-tagged positions."""
        started = time.perf_counter()
        await self._ks.engage(tenant_id, reason=reason, actor=actor, scope=scope)
        handles = [h for h in self._registry.all() if broker_keys is None or h.key in broker_keys]
        failed: list[str] = []
        closed_ids: list[str] = []
        failures: list[tuple[str, str]] = []
        skipped: list[str] = []

        async def sweep(h: BrokerHandle) -> None:
            try:
                budget = self._settings.kill_switch_timeout_seconds
                before = await asyncio.wait_for(h.broker.positions(), budget)
                results = await asyncio.wait_for(h.broker.close_tagged("*"), budget)
                summary = summarize_close(list(before), results)
            except Exception as exc:
                failed.append(h.key)
                failures.append((h.key, type(exc).__name__))
                return
            closed_ids.extend(summary.closed)
            failures.extend(summary.failed)
            skipped.extend(summary.skipped_untagged)
            for pid in summary.closed:
                await self._mark_closed(tenant_id, h.venue.value, pid, "kill_switch")

        await asyncio.gather(*(sweep(h) for h in handles))
        result = SweepResult(CloseSummary(closed=tuple(closed_ids), failed=tuple(failures), skipped_untagged=tuple(skipped)),
                             time.perf_counter() - started, tuple(failed))  # fmt: skip
        await audit.append(
            self._store.db, tenant_id, self._clock, self._ids, actor=actor, action="kill_switch.sweep", target=scope,
            after={"closed": list(result.summary.closed), "failed": [list(f) for f in result.summary.failed], "brokers_failed": list(failed)},
        )  # fmt: skip
        return result

    async def _mark_closed(
        self, tenant_id: uuid.UUID, venue: str, venue_position_id: str, reason: str
    ) -> None:
        for rec in await self._store.open_positions(tenant_id, venue):
            if rec.venue_position_id == venue_position_id:
                await self._store.close_position(
                    tenant_id, rec.id, price=None, reason=reason, pnl=None
                )

    async def close_position(
        self,
        tenant_id: uuid.UUID,
        broker_key: str,
        venue_position_id: str,
        *,
        reason: str,
        actor: str,
    ) -> Order:
        handle = self._registry.get(broker_key)
        order = await handle.broker.close_position(venue_position_id)
        await self._mark_closed(tenant_id, handle.venue.value, venue_position_id, reason)
        await audit.append(self._store.db, tenant_id, self._clock, self._ids, actor=actor, action="execution.close_position",
                           target=venue_position_id, after={"reason": reason})  # fmt: skip
        return order

    async def reduce_position(
        self,
        tenant_id: uuid.UUID,
        broker_key: str,
        venue_position_id: str,
        qty: Decimal,
        *,
        actor: str,
    ) -> Order:
        handle = self._registry.get(broker_key)
        order = await handle.broker.reduce_position(venue_position_id, qty)
        for rec in await self._store.open_positions(tenant_id, handle.venue.value):
            if rec.venue_position_id == venue_position_id:
                await self._store.update_position(tenant_id, rec.id, qty=rec.qty - qty)
        await audit.append(self._store.db, tenant_id, self._clock, self._ids, actor=actor, action="execution.reduce_position",
                           target=venue_position_id, after={"qty": str(qty)})  # fmt: skip
        return order

    async def modify_stops(
        self,
        tenant_id: uuid.UUID,
        broker_key: str,
        venue_position_id: str,
        sl: Decimal | None,
        tp: Decimal | None,
        *,
        actor: str,
    ) -> None:
        handle = self._registry.get(broker_key)
        pos = await handle.broker.modify_stops(venue_position_id, sl, tp)
        for rec in await self._store.open_positions(tenant_id, handle.venue.value):
            if rec.venue_position_id == venue_position_id:
                await self._store.update_position(tenant_id, rec.id, sl=pos.sl, tp=pos.tp)
        await audit.append(self._store.db, tenant_id, self._clock, self._ids, actor=actor, action="execution.modify_stops",
                           target=venue_position_id, after={"sl": str(pos.sl), "tp": str(pos.tp)})  # fmt: skip

    async def cancel(
        self, tenant_id: uuid.UUID, broker_key: str, venue_order_id: str, *, actor: str
    ) -> Order:
        handle = self._registry.get(broker_key)
        order = await handle.broker.cancel(venue_order_id)
        await audit.append(
            self._store.db,
            tenant_id,
            self._clock,
            self._ids,
            actor=actor,
            action="execution.cancel",
            target=venue_order_id,
        )
        return order

    async def _audit(self, req: ExecutionRequest, action: str, after: dict[str, object]) -> None:
        await audit.append(
            self._store.db, req.tenant_id, self._clock, self._ids, actor=req.confirmed_by or "system", action=action,
            target=str(req.decision_id), after=after, correlation_id=str(req.decision_id).replace("-", ""),
        )  # fmt: skip
