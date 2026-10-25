"""FR-M6-02: ATR levels per profile, advisory (LLM/structure) levels as hints only, tick-grid rounding."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.core.enums import Side, TradeProfile
from app.risk.levels import compute_levels
from app.risk.profiles import PROFILES, profile_spec

D = Decimal
ENTRY, ATR, TICK = D(2000), D("5.5"), D("0.01")


def test_atr_levels_per_profile() -> None:
    expected = {  # (stop distance, reward:risk)
        TradeProfile.SCALP: (D("5.5"), D("1.5")),
        TradeProfile.INTRADAY: (D("8.25"), D("2")),
        TradeProfile.SWING: (D("11"), D("2.5")),
        TradeProfile.POSITIONAL: (D("16.5"), D("3")),
    }
    for profile, (stop, rr) in expected.items():
        lv = compute_levels(Side.BUY, ENTRY, ATR, TICK, profile_spec(profile))
        assert lv.stop_distance == stop and lv.reward_risk == rr and lv.sl == ENTRY - stop
        assert lv.tp == ENTRY + stop * rr and lv.notes == ()
        assert lv.reward_risk >= PROFILES[profile].min_rr  # NEVER below the profile minimum


def test_sell_side_mirrors_and_stops_round_away_targets_round_toward() -> None:
    p = profile_spec(TradeProfile.INTRADAY)
    lv = compute_levels(Side.SELL, D("2000.003"), D("5.5"), D("0.01"), p)
    assert lv.sl > D("2000.003") and lv.tp < D("2000.003")
    assert lv.sl == D("2008.26")  # 2008.253 rounded UP (away from entry)
    # target distance derives from the ROUNDED stop (8.257) so the realised reward:risk stays honest
    assert lv.tp == D("1983.49") and lv.reward_risk > D("1.99")
    buy = compute_levels(Side.BUY, D("2000.003"), D("5.5"), D("0.01"), p)
    assert buy.sl == D("1991.75") and buy.tp == D(
        "2016.50"
    )  # 1991.753 down (away), 2016.503 down (toward)


def test_advisory_stop_used_only_when_valid() -> None:
    p = profile_spec(TradeProfile.INTRADAY)  # bounds: 0.75 x ATR (4.125) .. 3 x ATR (16.5)
    used = compute_levels(Side.BUY, ENTRY, ATR, TICK, p, advisory_stop=D("1994"))
    assert used.stop_distance == 6 and "advisory_stop_used" in used.notes
    cases = {
        D("2001"): "wrong_side", D("1999"): "too_tight", D("1900"): "too_wide",
    }  # fmt: skip
    for stop, why in cases.items():
        lv = compute_levels(Side.BUY, ENTRY, ATR, TICK, p, advisory_stop=stop)
        assert lv.stop_distance == D("8.25") and f"advisory_stop_ignored:{why}" in lv.notes
    sell = compute_levels(Side.SELL, ENTRY, ATR, TICK, p, advisory_stop=D("2006"))
    assert sell.sl == D(2006)


def test_advisory_target_used_only_within_reward_risk_bounds() -> None:
    p = profile_spec(TradeProfile.INTRADAY)  # rr must be within [1.5, 5]
    used = compute_levels(Side.BUY, ENTRY, ATR, TICK, p, advisory_target=D("2024.75"))  # rr 3.0
    assert used.reward_risk == 3 and "advisory_target_used" in used.notes
    for target in (D("2010"), D("2100"), D("1990")):  # rr 1.2 (too low), 12 (too high), wrong side
        lv = compute_levels(Side.BUY, ENTRY, ATR, TICK, p, advisory_target=target)
        assert lv.reward_risk == 2 and "advisory_target_ignored:rr_out_of_bounds" in lv.notes
    short = compute_levels(Side.SELL, ENTRY, ATR, TICK, p, advisory_target=D("1975.25"))
    assert short.reward_risk == 3


def test_stop_is_never_zero_width() -> None:
    p = profile_spec(TradeProfile.SCALP)
    off_grid = D("2000.004")  # entry between ticks: rounding alone would leave a sub-tick stop
    lv = compute_levels(Side.BUY, off_grid, D("0.001"), D("0.01"), p)
    assert lv.stop_distance == D("0.01") and "stop_widened_to_one_tick" in lv.notes
    sell = compute_levels(Side.SELL, D("1999.996"), D("0.001"), D("0.01"), p)
    assert sell.sl == D("1999.996") + D("0.01") and "stop_widened_to_one_tick" in sell.notes
    on_grid = compute_levels(Side.BUY, ENTRY, D("0.001"), D("0.01"), p)
    assert on_grid.stop_distance == D("0.01") and on_grid.notes == ()  # a full tick from rounding


def test_target_is_pushed_out_when_rounding_would_break_the_minimum_reward_risk() -> None:
    p = profile_spec(
        TradeProfile.SCALP
    )  # target_rr 1.5, min 1.2 - make rounding bite with a coarse tick
    coarse = compute_levels(Side.BUY, D("100"), D("0.4"), D("0.5"), p)
    assert coarse.reward_risk >= p.min_rr
    from dataclasses import replace

    tight = replace(
        p, target_rr=D("1.2"), min_rr=D("1.2")
    )  # exactly at the floor: rounding must not undercut it
    lv = compute_levels(Side.SELL, D("100"), D("0.4"), D("0.5"), tight)
    assert lv.reward_risk >= D("1.2")
    forced = replace(
        p, target_rr=D("1.0"), min_rr=D("1.2")
    )  # target below the floor: loop lifts it
    lifted = compute_levels(Side.BUY, D("100"), D("0.4"), D("0.5"), forced)
    assert lifted.reward_risk >= D("1.2")


@pytest.mark.parametrize("profile", list(TradeProfile))
def test_profiles_are_internally_consistent(profile: TradeProfile) -> None:
    p = PROFILES[profile]
    assert p.min_stop_atr < p.sl_atr_mult < p.max_stop_atr
    assert p.min_rr <= p.target_rr <= p.max_rr and p.max_hold_minutes > 0 and p.timeframes
    assert p.requires_square_off is (profile in (TradeProfile.SCALP, TradeProfile.INTRADAY))
