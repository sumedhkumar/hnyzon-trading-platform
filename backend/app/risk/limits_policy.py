"""Limit-change policy (FR-M6-14): tightening is instant, loosening takes effect after a cooling-off period.

Pure: ``propose`` returns a new ``LimitsRecord`` plus the list of per-field decisions (the caller writes
them to the audit log). Every ``RiskLimits`` field MUST be classified in ``DIRECTION`` - a test fails if a
new field is added without a decision, so a limit can never silently bypass the cooling-off.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any, Literal

from pydantic import Field

from app.core.models.base import FrozenModel, UtcDatetime
from app.risk.limits import RiskLimits

COOLING_OFF = timedelta(hours=24)
Change = Literal["tighter", "looser", "same"]

# "lower" = a smaller value is the stricter setting, "higher" = a larger one is stricter
LOWER_IS_TIGHTER = frozenset({
    "risk_pct", "user_max_risk_pct", "daily_loss_cap_pct", "weekly_loss_cap_pct", "max_drawdown_cap_pct",
    "max_open_positions", "max_positions_per_instrument", "max_positions_per_direction",
    "max_positions_per_correlation_group", "max_account_age_seconds", "reduce_factor", "reduce_loss_streak",
    "reduce_budget_used_pct", "max_orders_per_minute", "max_leverage", "account_leverage",
})  # fmt: skip
HIGHER_IS_TIGHTER = frozenset({
    "min_stop_spread_multiple", "confidence_floor", "liquidation_buffer_pct", "maintenance_margin_rate",
    "circuit_buffer_pct",
})  # fmt: skip
TRUE_IS_TIGHTER = frozenset({"news_blackout_auto"})
FALSE_IS_TIGHTER = frozenset({
    "allow_opposite_position", "allow_auto_rules_only", "live_execution_enabled", "allow_naked_options",
})  # fmt: skip
SUBSET_IS_TIGHTER = frozenset({"allowed_instruments", "allowed_product_types"})
SPECIAL = frozenset({"allowed_sessions", "correlation_groups", "mis_entry_cutoff_ist"})
DIRECTION = (
    LOWER_IS_TIGHTER
    | HIGHER_IS_TIGHTER
    | TRUE_IS_TIGHTER
    | FALSE_IS_TIGHTER
    | SUBSET_IS_TIGHTER
    | SPECIAL
)


def _cmp(old: Any, new: Any, lower_tighter: bool) -> Change:
    if new == old:
        return "same"
    return "tighter" if (new < old) == lower_tighter else "looser"


def _sessions(old: tuple[str, ...], new: tuple[str, ...]) -> Change:
    if set(new) == set(old):
        return "same"
    if not old:  # any -> specific
        return "tighter"
    if not new:  # specific -> any
        return "looser"
    return "tighter" if set(new) < set(old) else "looser"


def _groups(old: tuple[tuple[str, ...], ...], new: tuple[tuple[str, ...], ...]) -> Change:
    o, n = {frozenset(g) for g in old}, {frozenset(g) for g in new}
    if o == n:
        return "same"
    covered = all(
        any(og <= ng for ng in n) for og in o
    )  # every old group is still (at least) as wide
    return "tighter" if covered else "looser"


def classify(field: str, old: Any, new: Any) -> Change:
    if field in LOWER_IS_TIGHTER:
        return _cmp(old, new, True)
    if field in HIGHER_IS_TIGHTER:
        return _cmp(old, new, False)
    if field in TRUE_IS_TIGHTER:
        return "same" if new == old else ("tighter" if new else "looser")
    if field in FALSE_IS_TIGHTER:
        return "same" if new == old else ("tighter" if not new else "looser")
    if field in SUBSET_IS_TIGHTER:
        return "same" if set(new) == set(old) else ("tighter" if set(new) < set(old) else "looser")
    if field == "allowed_sessions":
        return _sessions(old, new)
    if field == "correlation_groups":
        return _groups(old, new)
    t_old, t_new = old, new
    assert isinstance(t_old, time) and isinstance(t_new, time)
    return _cmp(t_old, t_new, True)  # an earlier cutoff is stricter


class PendingChange(FrozenModel):
    field: str
    new_value: Any
    requested_by: str
    requested_at: UtcDatetime
    effective_at: UtcDatetime


class ChangeEvent(FrozenModel):
    field: str
    decision: Literal["applied", "scheduled", "cancelled_pending"]
    old: Any
    new: Any
    effective_at: UtcDatetime
    actor: str


class LimitsRecord(FrozenModel):
    effective: RiskLimits = Field(default_factory=RiskLimits)
    pending: tuple[PendingChange, ...] = ()


def _with(limits: RiskLimits, updates: dict[str, Any]) -> RiskLimits:
    data = limits.model_dump()
    data.update(updates)
    return RiskLimits.model_validate(data)


def _safe_apply(limits: RiskLimits, field: str, value: Any) -> RiskLimits | None:
    """Apply one field; None when it would violate cross-field validation (e.g. risk_pct > user max)."""
    try:
        return _with(limits, {field: value})
    except ValueError:
        return None


def propose(
    record: LimitsRecord, proposed: RiskLimits, *, actor: str, now: datetime,
    cooling: timedelta = COOLING_OFF,
) -> tuple[LimitsRecord, tuple[ChangeEvent, ...]]:  # fmt: skip
    """Diff ``proposed`` against the effective limits and split the changes by direction."""
    record = resolve(record, now)  # promote anything already due so we diff against reality
    start = record.effective
    old_json, new_json = start.model_dump(mode="json"), proposed.model_dump(mode="json")
    effective = start
    events: list[ChangeEvent] = []
    pending = list(record.pending)

    def direction(field: str) -> Change:
        return classify(field, getattr(start, field), getattr(proposed, field))

    # tighten first, so dependent fields (risk_pct <= user_max_risk_pct) validate in a sane order
    for field in sorted(new_json, key=lambda f: 0 if direction(f) == "tighter" else 1):
        change = direction(field)
        had_pending = any(p.field == field for p in pending)
        pending = [p for p in pending if p.field != field]
        if change == "same":
            if had_pending:  # re-asserting today's value cancels a pending loosening
                events.append(ChangeEvent(field=field, decision="cancelled_pending", old=old_json[field],
                                          new=new_json[field], effective_at=now, actor=actor))  # fmt: skip
            continue
        applied = (
            _safe_apply(effective, field, getattr(proposed, field)) if change == "tighter" else None
        )
        if applied is not None:
            effective = applied
            events.append(ChangeEvent(field=field, decision="applied", old=old_json[field], new=new_json[field],
                                      effective_at=now, actor=actor))  # fmt: skip
            continue
        # looser, or a tightening that cannot stand alone: wait out the cooling-off period
        pending.append(PendingChange(field=field, new_value=new_json[field], requested_by=actor,
                                     requested_at=now, effective_at=now + cooling))  # fmt: skip
        events.append(ChangeEvent(field=field, decision="scheduled", old=old_json[field], new=new_json[field],
                                  effective_at=now + cooling, actor=actor))  # fmt: skip
    return LimitsRecord(effective=effective, pending=tuple(pending)), tuple(events)


def resolve(record: LimitsRecord, now: datetime) -> LimitsRecord:
    """Promote pending changes whose cooling-off has elapsed (idempotent)."""
    due = sorted((p for p in record.pending if p.effective_at <= now), key=lambda p: p.effective_at)
    if not due:
        return record
    effective = record.effective
    still = list(record.pending)
    for change in due:
        applied = _safe_apply(effective, change.field, change.new_value)
        if applied is not None:
            effective = applied
            still.remove(change)
        # else: stays pending until a dependent field catches up (never applies an invalid combination)
    return LimitsRecord(effective=effective, pending=tuple(still))
