"""FR-M6-04..10, 15: every rule has a boundary test; the engine is fail-closed, complete and deterministic."""

from __future__ import annotations

import random
from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.enums import CalibrationStatus, RiskAction, Side
from app.core.models import Candle, Indicator
from app.risk.engine import RULESET_VERSION, assess
from app.risk.inputs import DataQuality, EventRisk, PerformanceState, RiskInputs, Signal
from app.risk.killswitch import KillSwitchState
from app.risk.limits import SYSTEM_HARD_CAP_RISK_PCT, RiskLimits
from tests.risk_rig import NOW, account, limits, mt5_gold, perf, position, snapshot

D = Decimal
GOLD = limits("XAUUSD")
EXPECTED_ORDER = (
    "kill_switch", "live_gate", "instrument_whitelist", "instrument_match", "session", "data_quality",
    "account_fresh", "currency", "daily_loss_cap", "weekly_loss_cap", "drawdown_cap", "order_rate",
    "broker_breaker", "opposite_position", "max_open_positions", "positions_per_instrument",
    "positions_per_direction", "correlation_group", "news_blackout", "product_type", "mis_cutoff",
    "naked_option", "circuit_limit",
)  # fmt: skip


def vetoes(decision) -> set[str]:
    return {r.rule for r in decision.reasons if r.outcome == "veto"}


def approved(decision) -> bool:
    return decision.action is not RiskAction.VETO


def with_(inputs: RiskInputs, **kw: object) -> RiskInputs:
    return inputs.model_copy(update=kw)


def test_baseline_scenario_is_approved_with_a_complete_ordered_reason_chain() -> None:
    d = assess(mt5_gold(), GOLD)
    assert d.action is RiskAction.APPROVE and d.ruleset_version == RULESET_VERSION
    names = tuple(r.rule for r in d.reasons)
    assert names[: len(EXPECTED_ORDER)] == EXPECTED_ORDER  # fixed, documented order
    assert names[len(EXPECTED_ORDER) :] == ("levels", "stop_vs_spread", "sizing", "confidence_gate")
    assert all(r.outcome in ("pass", "note") for r in d.reasons)
    assert d.requires_manual_confirm is True and d.pause_strategy is False
    assert d.size_factor == 1 and d.calibration_status is CalibrationStatus.NOT_CALIBRATED


def test_every_missing_input_blocks_and_is_named() -> None:
    """FR-M6-10 / PRD acceptance: a missing positions feed (or any input) blocks the trade."""
    base = mt5_gold()
    thin_snapshot = snapshot("XAUUSD", "2000", "5.5", "0.3", "london", base.spec)
    cases: dict[str, dict[str, object]] = {
        "account": {"account": None},
        "positions": {"positions": None},
        "spec": {"spec": None},
        "snapshot": {"snapshot": None},
        "data_quality": {"data_quality": None},
        "events": {"events": None},
        "performance": {"performance": None},
        "kill_switch": {"kill_switch": None},
        "snapshot.candles": {"snapshot": thin_snapshot.model_copy(update={"candles": ()})},
        "snapshot.atr14": {"snapshot": thin_snapshot.model_copy(update={"indicators": ()})},
        "performance.peak_equity": {"performance": PerformanceState(week_start_equity=D(10000))},
        "performance.week_start_equity": {"performance": PerformanceState(peak_equity=D(10000))},
    }
    for name, update in cases.items():
        d = assess(with_(base, **update), GOLD)
        assert d.action is RiskAction.VETO and d.size == 0 and d.sl is None, name
        assert any(
            r.rule == "inputs" and r.detail == f"missing input: {name}" for r in d.reasons
        ), name
    everything = assess(
        RiskInputs(instrument="XAUUSD", signal=Signal(direction=Side.BUY, source="ai"), now=NOW),
        GOLD,
    )
    assert (
        len([r for r in everything.reasons if r.rule == "inputs"]) == 8
    )  # all eight named at once


def test_kill_switch_blocks_new_entries() -> None:
    ks = KillSwitchState(engaged=True, reason="manual panic", engaged_by="alice", engaged_at=NOW)
    for mode in ("manual", "auto"):
        d = assess(with_(mt5_gold(), kill_switch=ks, mode=mode), GOLD)
        assert "kill_switch" in vetoes(d) and "manual panic" in " ".join(
            r.detail for r in d.reasons
        )


def test_live_account_requires_the_live_flag() -> None:
    from app.core.enums import Environment, Venue

    live = account(Venue.MT5, "USD", "10000", env=Environment.LIVE)
    assert "live_gate" in vetoes(assess(with_(mt5_gold(), account=live), GOLD))
    enabled = limits("XAUUSD", live_execution_enabled=True)
    assert approved(assess(with_(mt5_gold(), account=live), enabled))


def test_instrument_whitelist_fails_closed() -> None:
    assert "instrument_whitelist" in vetoes(
        assess(mt5_gold(), RiskLimits())
    )  # empty list = nothing may trade
    assert "instrument_whitelist" in vetoes(assess(mt5_gold(), limits("EURUSD")))


def test_instrument_mismatch_is_vetoed() -> None:
    d = assess(with_(mt5_gold(), instrument="EURUSD"), limits("EURUSD"))
    assert vetoes(d) == {"instrument_match"}


def test_session_rule() -> None:
    assert approved(assess(mt5_gold(), limits("XAUUSD", allowed_sessions=("london", "new_york"))))
    assert "session" in vetoes(assess(mt5_gold(), limits("XAUUSD", allowed_sessions=("asia",))))
    spec = mt5_gold().spec
    no_session = snapshot("XAUUSD", "2000", "5.5", "0.3", None, spec)
    assert "session" in vetoes(
        assess(
            with_(mt5_gold(), snapshot=no_session), limits("XAUUSD", allowed_sessions=("london",))
        )
    )


def test_unusable_data_blocks() -> None:
    bad = DataQuality(usable=False, blocking=("stale", "gap:3"))
    d = assess(with_(mt5_gold(), data_quality=bad), GOLD)
    assert vetoes(d) == {"data_quality"} and "stale, gap:3" in next(
        r.detail for r in d.reasons if r.rule == "data_quality"
    )
    unspecified = assess(with_(mt5_gold(), data_quality=DataQuality(usable=False)), GOLD)
    assert "unspecified" in next(r.detail for r in unspecified.reasons if r.rule == "data_quality")


def test_stale_account_blocks() -> None:
    old = mt5_gold().account.model_copy(update={"as_of": NOW - timedelta(seconds=121)})  # type: ignore[union-attr]
    assert vetoes(assess(with_(mt5_gold(), account=old), GOLD)) == {"account_fresh"}
    fine = old.model_copy(update={"as_of": NOW - timedelta(seconds=120)})
    assert approved(
        assess(with_(mt5_gold(), account=fine), GOLD)
    )  # boundary: exactly at the limit passes
    future = old.model_copy(update={"as_of": NOW + timedelta(seconds=10)})
    assert vetoes(assess(with_(mt5_gold(), account=future), GOLD)) == {"account_fresh"}
    skew = old.model_copy(
        update={"as_of": NOW + timedelta(seconds=3)}
    )  # small clock skew tolerated
    assert approved(assess(with_(mt5_gold(), account=skew), GOLD))


def test_currency_mismatch_blocks() -> None:
    eur = mt5_gold().account.model_copy(update={"currency": "EUR"})  # type: ignore[union-attr]
    assert vetoes(assess(with_(mt5_gold(), account=eur), GOLD)) == {"currency"}


@pytest.mark.parametrize(
    ("realised", "blocked"), [("-299.99", False), ("-300", True), ("-450", True), ("120", False)]
)
def test_daily_loss_cap_boundary(realised: str, blocked: bool) -> None:
    acct = mt5_gold().account.model_copy(update={"realized_pnl_today": D(realised)})  # type: ignore[union-attr]
    d = assess(with_(mt5_gold(), account=acct), GOLD)
    assert ("daily_loss_cap" in vetoes(d)) is blocked


def test_daily_loss_counts_floating_pnl_too() -> None:
    acct = mt5_gold().account.model_copy(
        update={"realized_pnl_today": D("-100"), "floating_pnl": D("-200")}
    )  # type: ignore[union-attr]
    assert "daily_loss_cap" in vetoes(assess(with_(mt5_gold(), account=acct), GOLD))


def test_weekly_loss_cap() -> None:
    for pnl, blocked in (("-599.99", False), ("-600", True)):
        p = PerformanceState(week_pnl=D(pnl), week_start_equity=D(10000), peak_equity=D(10000))
        assert (
            "weekly_loss_cap" in vetoes(assess(with_(mt5_gold(), performance=p), GOLD))
        ) is blocked


def test_drawdown_cap_pauses_the_strategy() -> None:
    p = PerformanceState(week_start_equity=D(10000), peak_equity=D(12000))  # 16.7% below peak
    d = assess(with_(mt5_gold(), performance=p), GOLD)
    assert "drawdown_cap" in vetoes(d) and d.pause_strategy is True
    below = PerformanceState(week_start_equity=D(10000), peak_equity=D(11000))  # 9.09% < 10%
    ok_ = assess(with_(mt5_gold(), performance=below), GOLD)
    assert approved(ok_) and ok_.pause_strategy is False
    new_high = PerformanceState(
        week_start_equity=D(10000), peak_equity=D(9000)
    )  # equity above its recorded peak
    assert approved(assess(with_(mt5_gold(), performance=new_high), GOLD))
    zero_peak = PerformanceState(week_start_equity=D(10000), peak_equity=D(0))
    assert approved(assess(with_(mt5_gold(), performance=zero_peak), GOLD))
    other = assess(
        with_(
            mt5_gold(),
            kill_switch=KillSwitchState(engaged=True, reason="x", engaged_by="a", engaged_at=NOW),
        ),
        GOLD,
    )
    assert other.pause_strategy is False  # only the drawdown cap pauses


def test_order_rate_limit() -> None:
    for n, blocked in ((4, False), (5, True), (50, True)):
        p = PerformanceState(week_start_equity=D(10000), peak_equity=D(10000), orders_last_minute=n)
        assert ("order_rate" in vetoes(assess(with_(mt5_gold(), performance=p), GOLD))) is blocked
    assert "order_rate" in vetoes(assess(mt5_gold(), limits("XAUUSD", max_orders_per_minute=0)))


def test_broker_breaker() -> None:
    p = PerformanceState(week_start_equity=D(10000), peak_equity=D(10000), breaker_open=True)
    assert vetoes(assess(with_(mt5_gold(), performance=p), GOLD)) == {"broker_breaker"}


def test_opposite_position() -> None:
    sell = (position("XAUUSD", Side.SELL),)
    d = assess(with_(mt5_gold(), positions=sell), GOLD)
    assert "opposite_position" in vetoes(d)
    reversal = limits("XAUUSD", allow_opposite_position=True, max_positions_per_instrument=2)
    assert approved(assess(with_(mt5_gold(), positions=sell), reversal))
    other_instrument = (position("EURUSD", Side.SELL),)
    assert approved(assess(with_(mt5_gold(), positions=other_instrument), GOLD))


def test_exposure_caps() -> None:
    gold_buy = (position("XAUUSD", Side.BUY),)
    assert "positions_per_instrument" in vetoes(assess(with_(mt5_gold(), positions=gold_buy), GOLD))
    two_elsewhere = (position("EURUSD", Side.BUY, "a"), position("GBPUSD", Side.SELL, "b"))
    assert approved(assess(with_(mt5_gold(), positions=two_elsewhere), GOLD))
    assert "max_open_positions" in vetoes(
        assess(with_(mt5_gold(), positions=two_elsewhere), limits("XAUUSD", max_open_positions=2))
    )
    buys = (position("EURUSD", Side.BUY, "a"), position("GBPUSD", Side.BUY, "b"))
    d = assess(with_(mt5_gold(), positions=buys), GOLD)
    assert "positions_per_direction" in vetoes(d)  # two BUYs open, cap 2
    sells = (position("EURUSD", Side.SELL, "a"), position("GBPUSD", Side.SELL, "b"))
    assert approved(
        assess(with_(mt5_gold(), positions=sells), GOLD)
    )  # signal is BUY, only SELLs open


def test_correlation_group_cap() -> None:
    lim = limits("XAUUSD", correlation_groups=(("XAUUSD", "XAGUSD"),))
    silver = (position("XAGUSD", Side.BUY),)
    assert "correlation_group" in vetoes(assess(with_(mt5_gold(), positions=silver), lim))
    assert approved(assess(with_(mt5_gold(), positions=(position("EURUSD", Side.BUY),)), lim))
    grouped_elsewhere = limits("XAUUSD", correlation_groups=(("EURUSD", "GBPUSD"),))
    assert approved(
        assess(with_(mt5_gold(), positions=silver), grouped_elsewhere)
    )  # gold is in no group


def test_news_blackout_auto_only_and_feed_down_fails_open() -> None:
    blackout = EventRisk(blackout_active=True, events=("NFP",))
    assert "news_blackout" in vetoes(assess(with_(mt5_gold(), mode="auto", events=blackout), GOLD))
    assert approved(
        assess(with_(mt5_gold(), mode="manual", events=blackout), GOLD)
    )  # humans may override
    assert approved(
        assess(
            with_(mt5_gold(), mode="auto", events=blackout),
            limits("XAUUSD", news_blackout_auto=False),
        )
    )
    no_names = EventRisk(blackout_active=True)
    assert "unspecified" in next(
        r.detail
        for r in assess(with_(mt5_gold(), mode="auto", events=no_names), GOLD).reasons
        if r.rule == "news_blackout"
    )
    down = EventRisk(feed_ok=False, note="timeout")
    d = assess(with_(mt5_gold(), mode="auto", events=down), GOLD)
    assert approved(d)  # fails OPEN ...
    note = next(r for r in d.reasons if r.rule == "news_blackout")
    assert (
        note.outcome == "note" and "fails open" in note.detail and "timeout" in note.detail
    )  # ... but loudly
    clear = assess(with_(mt5_gold(), mode="auto"), GOLD)
    assert (
        next(r for r in clear.reasons if r.rule == "news_blackout").detail == "no blackout window"
    )


def test_stop_inside_spread_is_vetoed() -> None:
    spec = mt5_gold().spec
    wide = snapshot("XAUUSD", "2000", "5.5", "5", "london", spec)  # 3 x 5 = 15 > 8.25
    d = assess(with_(mt5_gold(), snapshot=wide), GOLD)
    assert vetoes(d) == {"stop_vs_spread"} and d.size == 0
    just_ok = snapshot(
        "XAUUSD", "2000", "5.5", "2.75", "london", spec
    )  # 3 x 2.75 = 8.25: boundary passes
    assert approved(assess(with_(mt5_gold(), snapshot=just_ok), GOLD))
    no_spread = mt5_gold().snapshot.model_copy(update={"spread": None})  # type: ignore[union-attr]
    assert approved(
        assess(with_(mt5_gold(), snapshot=no_spread), GOLD)
    )  # data-health owns missing spread


def test_size_below_minimum_is_vetoed() -> None:
    tiny = account(__import__("app.core.enums", fromlist=["Venue"]).Venue.MT5, "USD", "100")
    d = assess(with_(mt5_gold(), account=tiny, performance=perf("100")), GOLD)
    assert (
        vetoes(d) == {"size_below_minimum"}
        and d.size == 0
        and "minimum size" in d.reasons[-1].detail
    )


def test_reductions_do_not_compound() -> None:
    base = assess(mt5_gold(), GOLD)
    assert base.size == D("0.12")
    one = assess(with_(mt5_gold(), events=EventRisk(high_impact_near=True)), GOLD)
    assert (one.action, one.size, one.size_factor) == (RiskAction.REDUCE, D("0.06"), D("0.5"))
    streak = PerformanceState(week_start_equity=D(10000), peak_equity=D(10000), loss_streak=3)
    assert assess(with_(mt5_gold(), performance=streak), GOLD).size == D("0.06")
    acct = mt5_gold().account.model_copy(
        update={"realized_pnl_today": D("-150")}
    )  # 50% of the 300 budget
    budget = assess(with_(mt5_gold(), account=acct), GOLD)
    assert budget.size == D("0.06") and {r.rule for r in budget.reasons} >= {"reduce_budget"}
    under = mt5_gold().account.model_copy(update={"realized_pnl_today": D("-149")})
    assert assess(with_(mt5_gold(), account=under), GOLD).action is RiskAction.APPROVE
    all_three = assess(
        with_(
            mt5_gold(), account=acct, performance=streak, events=EventRisk(high_impact_near=True)
        ),
        GOLD,
    )
    assert all_three.size == D("0.06")  # ONE cut, not 0.125 x
    assert {r.rule for r in all_three.reasons if r.outcome == "reduce"} == {
        "reduce_event",
        "reduce_streak",
        "reduce_budget",
    }
    two_streak = PerformanceState(week_start_equity=D(10000), peak_equity=D(10000), loss_streak=2)
    assert assess(with_(mt5_gold(), performance=two_streak), GOLD).action is RiskAction.APPROVE


def test_reduction_that_falls_below_the_minimum_vetoes_instead_of_rounding_up() -> None:
    from app.core.enums import Venue

    acct = account(Venue.MT5, "USD", "825")  # 1% = 8.25 -> exactly 0.01 lot before the cut
    ins = with_(
        mt5_gold(), account=acct, performance=perf("825"), events=EventRisk(high_impact_near=True)
    )
    assert assess(with_(ins, events=EventRisk()), GOLD).size == D("0.01")
    d = assess(ins, GOLD)
    assert vetoes(d) == {"size_below_minimum"} and "reduced size" in d.reasons[-1].detail


def test_confidence_gate() -> None:
    def gate(**kw: object) -> bool:
        d = assess(with_(mt5_gold(mode="auto"), **kw), GOLD)
        assert approved(d)
        return d.requires_manual_confirm

    ai = Signal(direction=Side.BUY, source="ai", confidence=70)
    assert (
        gate(signal=ai, calibration=CalibrationStatus.CALIBRATED) is False
    )  # floor met AND validated
    assert gate(signal=ai) is True  # not calibrated yet
    assert (
        gate(
            signal=ai.model_copy(update={"confidence": 64}),
            calibration=CalibrationStatus.CALIBRATED,
        )
        is True
    )
    assert (
        gate(
            signal=ai.model_copy(update={"confidence": 65}),
            calibration=CalibrationStatus.CALIBRATED,
        )
        is False
    )
    assert (
        gate(
            signal=ai.model_copy(update={"confidence": None}),
            calibration=CalibrationStatus.CALIBRATED,
        )
        is True
    )
    rules_sig = Signal(direction=Side.BUY, source="rules", ai_reviewed=False)
    assert gate(signal=rules_sig) is True
    auto_rules = limits("XAUUSD", allow_auto_rules_only=True)
    assert (
        assess(with_(mt5_gold(mode="auto"), signal=rules_sig), auto_rules).requires_manual_confirm
        is False
    )
    manual = assess(with_(mt5_gold(), signal=ai, calibration=CalibrationStatus.CALIBRATED), GOLD)
    assert manual.requires_manual_confirm is True  # manual mode always needs a human click
    assert manual.calibration_status is CalibrationStatus.CALIBRATED


def test_the_decision_never_exceeds_the_risk_budget_or_the_hard_cap() -> None:
    d = assess(mt5_gold(), limits("XAUUSD", risk_pct=D("2"), user_max_risk_pct=D("2")))
    assert d.risk_pct_used is not None and d.risk_pct_used <= SYSTEM_HARD_CAP_RISK_PCT


def test_limits_validation_and_effective_risk() -> None:
    for kw in (
        {"user_max_risk_pct": D("2.01")}, {"risk_pct": D("1.5"), "user_max_risk_pct": D("1")},
        {"daily_loss_cap_pct": D(7)}, {"max_drawdown_cap_pct": D(5)},
    ):  # fmt: skip
        with pytest.raises(ValueError):
            RiskLimits(**kw)  # type: ignore[arg-type]
    assert RiskLimits(risk_pct=D("0.5")).effective_risk_pct() == D("0.5")


def test_identical_inputs_give_identical_outputs_over_1000_random_scenarios() -> None:
    from app.core.enums import Venue

    rng = random.Random(20261019)
    kinds: set[str] = set()
    for _ in range(1000):
        equity = D(rng.choice([300, 825, 5000, 10000, 250000]))
        acct = account(Venue.MT5, "USD", str(equity)).model_copy(update={
            "realized_pnl_today": D(rng.randint(-int(equity) // 8, int(equity) // 20)),
            "floating_pnl": D(rng.randint(-int(equity) // 20, 0)),
        })  # fmt: skip
        perfs = PerformanceState(
            week_pnl=D(rng.randint(-int(equity) // 8, int(equity) // 20)), week_start_equity=equity,
            peak_equity=equity * D(rng.choice(["1", "1.05", "1.3"])), loss_streak=rng.randint(0, 5),
            orders_last_minute=rng.randint(0, 7), breaker_open=rng.random() < 0.05,
        )  # fmt: skip
        positions = tuple(
            position(rng.choice(["XAUUSD", "EURUSD"]), rng.choice(list(Side)), f"p{i}")
            for i in range(rng.randint(0, 3))
        )
        sig = Signal(
            direction=rng.choice(list(Side)),
            source=rng.choice(["ai", "rules"]),
            confidence=rng.choice([None, 40, 70, 95]),
        )
        ins = with_(mt5_gold(mode=rng.choice(["manual", "auto"])), account=acct, performance=perfs, positions=positions, signal=sig,
                    events=EventRisk(high_impact_near=rng.random() < 0.3, blackout_active=rng.random() < 0.2),
                    calibration=rng.choice(list(CalibrationStatus)))  # fmt: skip
        lim = limits(
            "XAUUSD",
            max_open_positions=rng.randint(1, 4),
            allow_opposite_position=rng.random() < 0.5,
        )
        first, second = assess(ins, lim), assess(ins, lim)
        assert first.model_dump_json() == second.model_dump_json()
        kinds.add(first.action.value)
        if first.action is not RiskAction.VETO:
            assert (
                first.risk_pct_used is not None
                and first.risk_pct_used <= D("1.0")
                and first.sl is not None
            )
            assert first.size > 0
    assert kinds == {"approve", "reduce", "veto"}  # the sampler exercised every outcome


def test_candle_and_indicator_models_used_by_the_rig_are_the_core_ones() -> None:
    assert Candle.__module__.startswith("app.core") and Indicator.__module__.startswith("app.core")


def test_advisory_levels_are_hints_only_and_their_use_is_recorded() -> None:
    """FR-M3-07: an LLM-suggested stop influences the stop only inside the ATR bounds, and says so."""
    hint = Signal(
        direction=Side.BUY,
        source="ai",
        confidence=70,
        advisory_stop=D("1994"),
        advisory_target=D("2024.75"),
    )
    d = assess(with_(mt5_gold(), signal=hint), GOLD)
    assert d.sl == D("1994.00")
    notes = next(r for r in d.reasons if r.rule == "levels_notes")
    assert "advisory_stop_used" in notes.detail and "advisory_target_used" in notes.detail
    crazy = hint.model_copy(update={"advisory_stop": D("1500"), "advisory_target": D("9999")})
    ignored = assess(with_(mt5_gold(), signal=crazy), GOLD)
    assert ignored.sl == D("1991.75") and ignored.tp == D("2016.50")  # engine's own ATR levels win
    assert (
        "advisory_stop_ignored:too_wide"
        in next(r for r in ignored.reasons if r.rule == "levels_notes").detail
    )
    # no price in the decision can be an LLM string: every numeric field is a Decimal produced by the engine
    for value in (d.size, d.sl, d.tp, d.entry_price, d.risk_amount):
        assert isinstance(value, D)


def test_drawdown_cap_boundary_is_inclusive() -> None:
    """Exactly at the cap vetoes; one dollar short of it does not (kills the >= vs > mutation)."""
    cap20 = limits("XAUUSD", max_drawdown_cap_pct=D(20))
    at_cap = PerformanceState(
        week_start_equity=D(10000), peak_equity=D(12500)
    )  # (12500-10000)/12500 = 20%
    assert "drawdown_cap" in vetoes(assess(with_(mt5_gold(), performance=at_cap), cap20))
    just_under = PerformanceState(week_start_equity=D(10000), peak_equity=D(12499))
    assert approved(assess(with_(mt5_gold(), performance=just_under), cap20))
