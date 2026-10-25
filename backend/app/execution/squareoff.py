"""Trade-profile exits (FR-M7-09): square-off before the session ends and a maximum holding time.

``plan_square_off`` is pure (positions + a clock in, due exits out) so every rule is tested without a broker.
``SquareOffService`` is the thin runner: it resolves each open position's profile from its strategy (``strategy.profile``) and sends the
due exits through the Executor (the only order path). A failed exit is reported, never swallowed - the next run
retries it, and the position stays flagged as overdue.

Rules (a position is closed when any applies; the first match is the stated reason):

* ``session_end``  the profile requires square-off (scalp/intraday) or the position is a Dhan MIS product
                   (mandatory: the exchange auto-squares at ~15:20 IST at worse prices) and the session ends
                   within ``lead_minutes``. NSE closes 15:30 IST; forex closes the week Friday 17:00 New York.
                   24x7 venues (crypto) have no session end, only the holding limit.
* ``max_hold``     held for longer than the profile's ``max_hold_minutes``.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.brokers.registry import BrokerRegistry
from app.core.enums import TradeProfile, Venue
from app.core.interfaces import Clock
from app.core.logging import get_logger
from app.execution.executor import Executor
from app.execution.store import ExecutionStore
from app.platform.db.models import Strategy
from app.risk.profiles import profile_spec

log = get_logger(__name__)

IST = ZoneInfo("Asia/Kolkata")
NEW_YORK = ZoneInfo("America/New_York")
NSE_CLOSE = time(15, 30)
FOREX_WEEK_CLOSE = time(17, 0)
DEFAULT_LEAD_MINUTES = (
    15  # NSE: flat by 15:15 IST, ahead of the exchange's own 15:20 auto square-off
)
Reason = Literal["session_end", "max_hold"]
SESSION_CALENDARS = ("nse_cash", "nse_fno", "forex_24x5")


def profile_from_column(value: str | None) -> TradeProfile:
    """``strategy.profile`` -> profile. Anything unreadable falls back to INTRADAY (flat by the close, 12h cap)."""
    try:
        return TradeProfile(str(value))
    except ValueError:
        return TradeProfile.INTRADAY


@dataclass(frozen=True)
class OpenPosition:
    record_id: uuid.UUID
    venue_position_id: str
    broker_key: str
    instrument: str
    venue: Venue
    profile: TradeProfile
    opened_at: datetime
    calendar: str = "24x7"
    product_type: str | None = None  # Dhan: MIS / CNC / NRML


@dataclass(frozen=True)
class SquareOffAction:
    position: OpenPosition
    reason: Reason
    due_at: datetime


def session_end(calendar: str, now: datetime) -> datetime | None:
    """The close of the session ``now`` falls in (the next one when between sessions); None for 24x7."""
    if calendar in ("nse_cash", "nse_fno"):
        local = now.astimezone(IST)
        return datetime.combine(local.date(), NSE_CLOSE, tzinfo=IST)
    if calendar == "forex_24x5":
        ny = now.astimezone(NEW_YORK)
        weekday = ny.weekday()  # Mon=0 .. Sun=6
        past_close = weekday == 4 and ny.time() >= FOREX_WEEK_CLOSE
        if weekday == 5 or (weekday == 6 and ny.time() < FOREX_WEEK_CLOSE) or past_close:
            days_back = (weekday - 4) % 7
            friday = ny.date() - timedelta(days=days_back)  # the week that just ended
        else:
            friday = ny.date() + timedelta(days=(4 - weekday) % 7)
        return datetime.combine(friday, FOREX_WEEK_CLOSE, tzinfo=NEW_YORK)
    return None


def plan_square_off(
    positions: list[OpenPosition], now: datetime, *, lead_minutes: int = DEFAULT_LEAD_MINUTES
) -> list[SquareOffAction]:
    actions: list[SquareOffAction] = []
    for pos in positions:
        spec = profile_spec(pos.profile)
        mandatory = spec.requires_square_off or (pos.product_type or "").upper() == "MIS"
        end = session_end(pos.calendar, now) if mandatory else None
        if end is not None and now >= end - timedelta(minutes=lead_minutes):
            actions.append(
                SquareOffAction(pos, "session_end", end - timedelta(minutes=lead_minutes))
            )
            continue
        deadline = pos.opened_at + timedelta(minutes=spec.max_hold_minutes)
        if now >= deadline:
            actions.append(SquareOffAction(pos, "max_hold", deadline))
    return actions


@dataclass(frozen=True)
class SquareOffReport:
    closed: tuple[str, ...]
    failed: tuple[tuple[str, str], ...]  # (venue_position_id, error)

    @property
    def clean(self) -> bool:
        return not self.failed


class SquareOffService:
    def __init__(
        self,
        store: ExecutionStore,
        executor: Executor,
        registry: BrokerRegistry,
        clock: Clock,
        *,
        lead_minutes: int = DEFAULT_LEAD_MINUTES,
        alert: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self._store, self._executor, self._registry, self._clock = store, executor, registry, clock
        self._lead, self._alert = lead_minutes, alert

    async def run_once(self, tenant_id: uuid.UUID) -> SquareOffReport:
        positions = await self._open(tenant_id)
        closed: list[str] = []
        failed: list[tuple[str, str]] = []
        for action in plan_square_off(positions, self._clock.now(), lead_minutes=self._lead):
            pos = action.position
            try:
                await self._executor.close_position(
                    tenant_id,
                    pos.broker_key,
                    pos.venue_position_id,
                    reason=action.reason,
                    actor="system:square-off",
                )
            except Exception as exc:
                failed.append((pos.venue_position_id, type(exc).__name__))
                log.error("square_off_failed", position=pos.venue_position_id, reason=action.reason)
                if self._alert is not None:
                    await self._alert(
                        f"square-off FAILED for {pos.instrument} {pos.venue_position_id} ({action.reason})"
                    )
                continue
            closed.append(pos.venue_position_id)
        return SquareOffReport(tuple(closed), tuple(failed))

    async def _open(self, tenant_id: uuid.UUID) -> list[OpenPosition]:
        records = [r for r in await self._store.open_positions(tenant_id) if r.venue_position_id]
        profiles = await self._profiles(tenant_id, {r.strategy_id for r in records})
        by_venue = {h.venue.value: h for h in self._registry.all()}
        out: list[OpenPosition] = []
        for r in records:
            handle = by_venue.get(r.venue)
            if handle is None or r.venue_position_id is None:
                continue  # no adapter for this venue right now: the reconciler reports it
            profile = profiles.get(r.strategy_id, TradeProfile.INTRADAY)
            try:
                calendar = (await handle.broker.instrument_spec(r.instrument)).hours_calendar
            except Exception:
                calendar = "24x7"  # unknown calendar: only the holding limit applies
                log.warning("square_off_calendar_unknown", instrument=r.instrument)
            mis = handle.venue is Venue.DHAN and profile_spec(profile).requires_square_off
            out.append(
                OpenPosition(
                    r.id,
                    r.venue_position_id,
                    handle.key,
                    r.instrument,
                    handle.venue,
                    profile,
                    r.opened_at,
                    calendar,
                    "MIS" if mis else None,
                )
            )
        return out

    async def _profiles(
        self, tenant_id: uuid.UUID, strategy_ids: set[uuid.UUID]
    ) -> dict[uuid.UUID, TradeProfile]:
        async with self._store.db.session(tenant_id) as s:
            rows = (
                await s.execute(
                    select(Strategy.id, Strategy.profile).where(Strategy.id.in_(strategy_ids))
                )
            ).all()
        return {sid: profile_from_column(profile) for sid, profile in rows}
