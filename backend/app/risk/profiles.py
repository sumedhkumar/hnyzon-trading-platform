"""Trade profiles (FR-M6-02, FR-M7-09): SL/TP style, minimum reward:risk, holding and square-off rules."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from app.core.enums import TradeProfile

D = Decimal


@dataclass(frozen=True)
class ProfileSpec:
    profile: TradeProfile
    timeframes: tuple[str, ...]
    sl_atr_mult: Decimal  # default stop distance in ATRs
    min_stop_atr: Decimal  # an advisory (structure) stop closer than this is ignored
    max_stop_atr: Decimal  # ... or wider than this
    target_rr: Decimal  # default take-profit as a multiple of the stop distance
    min_rr: Decimal  # the engine never produces a trade below this reward:risk
    max_rr: Decimal  # an advisory target beyond this is ignored (unrealistic)
    max_hold_minutes: int
    requires_square_off: bool  # positions must be flat by the session end (mandatory for Dhan MIS)


PROFILES: dict[TradeProfile, ProfileSpec] = {
    TradeProfile.SCALP: ProfileSpec(
        TradeProfile.SCALP,
        ("M1", "M5", "M15"),
        D("1.0"),
        D("0.5"),
        D("2.0"),
        D("1.5"),
        D("1.2"),
        D(4),
        60,
        True,
    ),
    TradeProfile.INTRADAY: ProfileSpec(
        TradeProfile.INTRADAY,
        ("M5", "M15", "M30", "H1"),
        D("1.5"),
        D("0.75"),
        D("3.0"),
        D(2),
        D("1.5"),
        D(5),
        12 * 60,
        True,
    ),
    TradeProfile.SWING: ProfileSpec(
        TradeProfile.SWING,
        ("H1", "H4", "D1"),
        D(2),
        D(1),
        D(4),
        D("2.5"),
        D(2),
        D(6),
        7 * 24 * 60,
        False,
    ),
    TradeProfile.POSITIONAL: ProfileSpec(
        TradeProfile.POSITIONAL,
        ("H4", "D1", "W1"),
        D(3),
        D("1.5"),
        D(6),
        D(3),
        D(2),
        D(8),
        30 * 24 * 60,
        False,
    ),
}


def profile_spec(profile: TradeProfile) -> ProfileSpec:
    return PROFILES[profile]
