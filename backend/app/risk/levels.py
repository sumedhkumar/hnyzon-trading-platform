"""Stop-loss / take-profit computation (FR-M6-02, FR-M3-07).

Every price comes from ATR and the instrument tick grid. An LLM- or rule-suggested ("advisory") structure
level is used ONLY if it is on the correct side of entry and within the profile's ATR bounds; otherwise it is
ignored and the reason is recorded. Stops round AWAY from entry (wider => smaller size, never more risk),
targets round TOWARD entry (never promise more than the grid allows).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from app.core.enums import Side
from app.risk.profiles import ProfileSpec
from app.risk.sizing import ceil_to, floor_to

MAX_TP_BUMPS = 20


@dataclass(frozen=True)
class Levels:
    sl: Decimal
    tp: Decimal
    stop_distance: Decimal
    reward_risk: Decimal
    notes: tuple[str, ...]


def _advisory_stop_distance(
    side: Side, entry: Decimal, atr: Decimal, profile: ProfileSpec, advisory: Decimal | None
) -> tuple[Decimal | None, str | None]:
    if advisory is None:
        return None, None
    dist = entry - advisory if side is Side.BUY else advisory - entry
    if dist <= 0:
        return None, "advisory_stop_ignored:wrong_side"
    if dist < profile.min_stop_atr * atr:
        return None, "advisory_stop_ignored:too_tight"
    if dist > profile.max_stop_atr * atr:
        return None, "advisory_stop_ignored:too_wide"
    return dist, "advisory_stop_used"


def compute_levels(
    side: Side,
    entry: Decimal,
    atr: Decimal,
    tick: Decimal,
    profile: ProfileSpec,
    *,
    advisory_stop: Decimal | None = None,
    advisory_target: Decimal | None = None,
) -> Levels:
    notes: list[str] = []
    adv_dist, note = _advisory_stop_distance(side, entry, atr, profile, advisory_stop)
    if note:
        notes.append(note)
    raw_dist = adv_dist if adv_dist is not None else atr * profile.sl_atr_mult

    sl = floor_to(entry - raw_dist, tick) if side is Side.BUY else ceil_to(entry + raw_dist, tick)
    stop_distance = abs(entry - sl)
    if stop_distance < tick:  # ATR collapsed below one tick: never produce a zero-width stop
        sl = entry - tick if side is Side.BUY else entry + tick
        stop_distance = tick
        notes.append("stop_widened_to_one_tick")

    rr = profile.target_rr
    if advisory_target is not None:
        tdist = advisory_target - entry if side is Side.BUY else entry - advisory_target
        adv_rr = tdist / stop_distance if tdist > 0 else Decimal(0)
        if adv_rr < profile.min_rr or adv_rr > profile.max_rr:
            notes.append("advisory_target_ignored:rr_out_of_bounds")
        else:
            rr = adv_rr
            notes.append("advisory_target_used")
    target_dist = stop_distance * rr
    tp = (
        floor_to(entry + target_dist, tick)
        if side is Side.BUY
        else ceil_to(entry - target_dist, tick)
    )
    reward = abs(tp - entry)
    bumps = 0
    while reward / stop_distance < profile.min_rr and bumps < MAX_TP_BUMPS:
        tp = (
            tp + tick if side is Side.BUY else tp - tick
        )  # rounding cost us a hair: push out a tick
        reward = abs(tp - entry)
        bumps += 1
    return Levels(
        sl=sl,
        tp=tp,
        stop_distance=stop_distance,
        reward_risk=reward / stop_distance,
        notes=tuple(notes),
    )
