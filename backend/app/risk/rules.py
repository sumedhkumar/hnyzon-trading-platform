"""Individual risk rules (FR-M6-04..12). Each is a pure function ``Ctx -> RiskReason``.

``RULE_CATALOG`` documents every rule (inputs, outcome, proving test) and is rendered into
``docs/risk-rules.md`` by ``scripts/gen_docs.py``; a test asserts every referenced test really exists.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.core.enums import MarketType, Side, Venue
from app.core.models import AccountState, InstrumentSpec, MarketSnapshot, Position, RiskReason
from app.risk.inputs import DataQuality, EventRisk, PerformanceState, RiskInputs
from app.risk.killswitch import KillSwitchState
from app.risk.limits import RiskLimits

IST = ZoneInfo("Asia/Kolkata")
D = Decimal
HUNDRED = D(100)


@dataclass(frozen=True)
class Ctx:
    """Inputs after the fail-closed presence check: nothing here is optional any more."""

    i: RiskInputs
    lim: RiskLimits
    account: AccountState
    positions: tuple[Position, ...]
    spec: InstrumentSpec
    snap: MarketSnapshot
    quality: DataQuality
    events: EventRisk
    perf: PerformanceState
    ks: KillSwitchState

    @property
    def side(self) -> Side:
        return self.i.signal.direction

    @property
    def equity(self) -> Decimal:
        return self.account.equity

    @property
    def entry(self) -> Decimal:
        return self.snap.candles[-1].close

    @property
    def daily_loss(self) -> Decimal:
        """Positive number = money lost today (realised + floating)."""
        return -(self.account.realized_pnl_today + self.account.floating_pnl)

    @property
    def daily_cap_amount(self) -> Decimal:
        return self.account.day_start_balance * self.lim.daily_loss_cap_pct / HUNDRED


def ok(rule: str, detail: str) -> RiskReason:
    return RiskReason(rule=rule, outcome="pass", detail=detail)


def veto(rule: str, detail: str) -> RiskReason:
    return RiskReason(rule=rule, outcome="veto", detail=detail)


def note(rule: str, detail: str) -> RiskReason:
    return RiskReason(rule=rule, outcome="note", detail=detail)


def reduce(rule: str, detail: str) -> RiskReason:
    return RiskReason(rule=rule, outcome="reduce", detail=detail)


def _count(positions: tuple[Position, ...], instrument: str, side: Side | None = None) -> int:
    return sum(
        1 for p in positions if p.instrument == instrument and (side is None or p.side is side)
    )


# ---- fail-closed presence (FR-M6-10) ---------------------------------------------------------------
def missing_inputs(i: RiskInputs) -> list[str]:
    checks: list[tuple[str, bool]] = [
        ("account", i.account is None),
        ("positions", i.positions is None),
        ("spec", i.spec is None),
        ("snapshot", i.snapshot is None),
        ("data_quality", i.data_quality is None),
        ("events", i.events is None),
        ("performance", i.performance is None),
        ("kill_switch", i.kill_switch is None),
        ("snapshot.candles", i.snapshot is not None and not i.snapshot.candles),
        ("snapshot.atr14", i.snapshot is not None and i.snapshot.indicator("atr14") is None),
        (
            "performance.peak_equity",
            i.performance is not None and i.performance.peak_equity is None,
        ),
        (
            "performance.week_start_equity",
            i.performance is not None and i.performance.week_start_equity is None,
        ),
    ]
    return [name for name, is_missing in checks if is_missing]


# ---- veto rules ------------------------------------------------------------------------------------
def kill_switch(c: Ctx) -> RiskReason:
    if c.ks.engaged:
        return veto("kill_switch", f"engaged by {c.ks.engaged_by}: {c.ks.reason}")
    return ok("kill_switch", "not engaged")


def live_gate(c: Ctx) -> RiskReason:
    if c.account.environment.value == "LIVE" and not c.lim.live_execution_enabled:
        return veto(
            "live_gate", "LIVE account but live execution is not enabled in the risk limits"
        )
    return ok("live_gate", f"environment {c.account.environment.value}")


def instrument_whitelist(c: Ctx) -> RiskReason:
    if c.i.instrument not in c.lim.allowed_instruments:
        return veto("instrument_whitelist", f"{c.i.instrument} is not in allowed_instruments")
    return ok("instrument_whitelist", f"{c.i.instrument} allowed")


def instrument_match(c: Ctx) -> RiskReason:
    if not (c.i.instrument == c.snap.instrument == c.spec.canonical):
        return veto(
            "instrument_match",
            f"signal {c.i.instrument}, snapshot {c.snap.instrument}, spec {c.spec.canonical} disagree",
        )
    return ok("instrument_match", "signal, snapshot and spec agree")


def session(c: Ctx) -> RiskReason:
    allowed = c.lim.allowed_sessions
    if not allowed:
        return ok("session", "any session allowed")
    if c.snap.session not in allowed:
        return veto("session", f"session {c.snap.session!r} not in {list(allowed)}")
    return ok("session", f"session {c.snap.session} allowed")


def data_quality(c: Ctx) -> RiskReason:
    if not c.quality.usable:
        return veto(
            "data_quality", "unusable data: " + ", ".join(c.quality.blocking or ("unspecified",))
        )
    return ok("data_quality", "data usable")


def account_fresh(c: Ctx) -> RiskReason:
    age = (c.i.now - c.account.as_of).total_seconds()
    if age > c.lim.max_account_age_seconds:
        return veto(
            "account_fresh",
            f"account state is {int(age)}s old (max {c.lim.max_account_age_seconds}s)",
        )
    if age < -5:
        return veto("account_fresh", f"account state is {int(-age)}s in the future")
    return ok("account_fresh", f"account state {int(max(age, 0))}s old")


def currency(c: Ctx) -> RiskReason:
    if c.account.currency != c.spec.currency:
        return veto(
            "currency",
            f"account {c.account.currency} vs instrument {c.spec.currency}: no FX conversion available",
        )
    return ok("currency", c.account.currency)


def daily_loss_cap(c: Ctx) -> RiskReason:
    cap = c.daily_cap_amount
    if c.daily_loss >= cap:
        return veto(
            "daily_loss_cap",
            f"lost {c.daily_loss:.2f} today, cap {cap:.2f} ({c.lim.daily_loss_cap_pct}%)",
        )
    return ok("daily_loss_cap", f"lost {max(c.daily_loss, D(0)):.2f} of {cap:.2f}")


def weekly_loss_cap(c: Ctx) -> RiskReason:
    start = c.perf.week_start_equity or D(0)  # presence guaranteed by missing_inputs
    cap = start * c.lim.weekly_loss_cap_pct / HUNDRED
    if -c.perf.week_pnl >= cap:
        return veto(
            "weekly_loss_cap",
            f"week P&L {c.perf.week_pnl:.2f}, cap -{cap:.2f} ({c.lim.weekly_loss_cap_pct}%)",
        )
    return ok("weekly_loss_cap", f"week P&L {c.perf.week_pnl:.2f} vs cap -{cap:.2f}")


def drawdown_cap(c: Ctx) -> RiskReason:
    peak = c.perf.peak_equity or D(0)
    drawdown_pct = (peak - c.equity) / peak * HUNDRED if peak > 0 else D(0)
    if drawdown_pct >= c.lim.max_drawdown_cap_pct:
        return veto(
            "drawdown_cap",
            f"drawdown {drawdown_pct:.2f}% >= cap {c.lim.max_drawdown_cap_pct}% - strategy must pause",
        )
    return ok("drawdown_cap", f"drawdown {max(drawdown_pct, D(0)):.2f}%")


def order_rate(c: Ctx) -> RiskReason:
    if c.perf.orders_last_minute >= c.lim.max_orders_per_minute:
        return veto(
            "order_rate",
            f"{c.perf.orders_last_minute} orders in the last minute (max {c.lim.max_orders_per_minute})",
        )
    return ok("order_rate", f"{c.perf.orders_last_minute} orders in the last minute")


def broker_breaker(c: Ctx) -> RiskReason:
    if c.perf.breaker_open:
        return veto("broker_breaker", "broker circuit breaker is open (repeated rejects/errors)")
    return ok("broker_breaker", "closed")


def opposite_position(c: Ctx) -> RiskReason:
    opposite = Side.SELL if c.side is Side.BUY else Side.BUY
    n = _count(c.positions, c.i.instrument, opposite)
    if n and not c.lim.allow_opposite_position:
        return veto(
            "opposite_position", f"{n} open {opposite.value} position(s) on {c.i.instrument}"
        )
    return ok("opposite_position", "none open" if not n else "allowed by limits")


def max_open_positions(c: Ctx) -> RiskReason:
    if len(c.positions) >= c.lim.max_open_positions:
        return veto(
            "max_open_positions", f"{len(c.positions)} open (max {c.lim.max_open_positions})"
        )
    return ok("max_open_positions", f"{len(c.positions)} open (max {c.lim.max_open_positions})")


def positions_per_instrument(c: Ctx) -> RiskReason:
    n = _count(c.positions, c.i.instrument)
    if n >= c.lim.max_positions_per_instrument:
        return veto(
            "positions_per_instrument",
            f"{n} open on {c.i.instrument} (max {c.lim.max_positions_per_instrument})",
        )
    return ok("positions_per_instrument", f"{n} open on {c.i.instrument}")


def positions_per_direction(c: Ctx) -> RiskReason:
    n = sum(1 for p in c.positions if p.side is c.side)
    if n >= c.lim.max_positions_per_direction:
        return veto(
            "positions_per_direction",
            f"{n} open {c.side.value} (max {c.lim.max_positions_per_direction})",
        )
    return ok("positions_per_direction", f"{n} open {c.side.value}")


def correlation_group(c: Ctx) -> RiskReason:
    group = next((g for g in c.lim.correlation_groups if c.i.instrument in g), None)
    if group is None:
        return ok("correlation_group", "instrument is in no correlation group")
    n = sum(1 for p in c.positions if p.instrument in group)
    if n >= c.lim.max_positions_per_correlation_group:
        return veto(
            "correlation_group",
            f"{n} open in correlated group {list(group)} (max {c.lim.max_positions_per_correlation_group})",
        )
    return ok("correlation_group", f"{n} open in correlated group")


def news_blackout(c: Ctx) -> RiskReason:
    if c.i.mode != "auto" or not c.lim.news_blackout_auto:
        return ok("news_blackout", "not applicable (manual mode or disabled)")
    if not c.events.feed_ok:
        return note(
            "news_blackout",
            f"calendar feed down - blackout could not run (fails open): {c.events.note}",
        )
    if c.events.blackout_active:
        return veto(
            "news_blackout",
            "high-impact event window: " + ", ".join(c.events.events or ("unspecified",)),
        )
    return ok("news_blackout", "no blackout window")


# ---- India (FR-M6-12) ------------------------------------------------------------------------------
def india_product_type(c: Ctx) -> RiskReason:
    if c.spec.venue is not Venue.DHAN:
        return ok("product_type", "not applicable (non-India venue)")
    product = c.i.product_type
    if product is None:
        return veto("product_type", "missing product type (MIS/CNC/NRML) for an India order")
    if product not in c.lim.allowed_product_types or product not in c.spec.product_types:
        return veto(
            "product_type",
            f"{product} not allowed here (limits {list(c.lim.allowed_product_types)}, instrument {list(c.spec.product_types)})",
        )
    return ok("product_type", product)


def india_mis_cutoff(c: Ctx) -> RiskReason:
    if c.spec.venue is not Venue.DHAN or c.i.product_type != "MIS":
        return ok("mis_cutoff", "not applicable")
    local = c.i.now.astimezone(IST).time()
    if local >= c.lim.mis_entry_cutoff_ist:
        return veto(
            "mis_cutoff",
            f"{local:%H:%M} IST is past the MIS entry cutoff {c.lim.mis_entry_cutoff_ist:%H:%M} (square-off approaching)",
        )
    return ok("mis_cutoff", f"{local:%H:%M} IST before cutoff")


def india_naked_option(c: Ctx) -> RiskReason:
    if (
        c.spec.market_type is MarketType.OPTIONS
        and c.side is Side.SELL
        and not c.lim.allow_naked_options
    ):
        return veto("naked_option", "selling options without cover is disabled")
    return ok("naked_option", "not a naked option sale")


def india_circuit(c: Ctx) -> RiskReason:
    circuit = c.i.circuit
    if c.spec.venue is not Venue.DHAN or circuit is None:
        return ok("circuit_limit", "not applicable or no circuit data")
    buffer = c.lim.circuit_buffer_pct / HUNDRED
    if c.entry <= circuit.lower * (1 + buffer) or c.entry >= circuit.upper * (1 - buffer):
        return veto(
            "circuit_limit",
            f"price {c.entry} is within {c.lim.circuit_buffer_pct}% of a circuit limit ({circuit.lower}-{circuit.upper})",
        )
    return ok("circuit_limit", "price away from circuit limits")


VETO_RULES = (
    kill_switch, live_gate, instrument_whitelist, instrument_match, session, data_quality, account_fresh,
    currency, daily_loss_cap, weekly_loss_cap, drawdown_cap, order_rate, broker_breaker, opposite_position,
    max_open_positions, positions_per_instrument, positions_per_direction, correlation_group, news_blackout,
    india_product_type, india_mis_cutoff, india_naked_option, india_circuit,
)  # fmt: skip


# ---- reductions (FR-M6-07) -------------------------------------------------------------------------
def reduction_triggers(c: Ctx) -> list[RiskReason]:
    out: list[RiskReason] = []
    if c.events.high_impact_near:
        out.append(reduce("reduce_event", "high-impact event within the window"))
    if c.perf.loss_streak >= c.lim.reduce_loss_streak:
        out.append(
            reduce(
                "reduce_streak", f"loss streak {c.perf.loss_streak} >= {c.lim.reduce_loss_streak}"
            )
        )
    cap = c.daily_cap_amount
    used = c.daily_loss / cap * HUNDRED if cap > 0 and c.daily_loss > 0 else D(0)
    if used >= c.lim.reduce_budget_used_pct:
        out.append(
            reduce(
                "reduce_budget",
                f"daily loss budget {used:.0f}% used (>= {c.lim.reduce_budget_used_pct}%)",
            )
        )
    return out


def stop_window(stop_distance: Decimal, spread: Decimal, mult: Decimal) -> bool:
    """True if the stop is far enough from the market relative to the spread."""
    return stop_distance >= spread * mult


@dataclass(frozen=True)
class RuleDoc:
    name: str
    kind: str
    inputs: str
    outcome: str
    test_id: str


RULE_CATALOG: tuple[RuleDoc, ...] = (
    RuleDoc("inputs", "fail-closed", "all inputs", "veto naming each missing input", "test_risk_engine.py::test_every_missing_input_blocks_and_is_named"),
    RuleDoc("kill_switch", "veto", "kill_switch", "veto while engaged", "test_risk_engine.py::test_kill_switch_blocks_new_entries"),
    RuleDoc("live_gate", "veto", "account.environment, limits.live_execution_enabled", "veto LIVE unless enabled", "test_risk_engine.py::test_live_account_requires_the_live_flag"),
    RuleDoc("instrument_whitelist", "veto", "limits.allowed_instruments", "veto if not listed (empty list = nothing)", "test_risk_engine.py::test_instrument_whitelist_fails_closed"),
    RuleDoc("instrument_match", "veto", "signal/snapshot/spec instrument", "veto on disagreement", "test_risk_engine.py::test_instrument_mismatch_is_vetoed"),
    RuleDoc("session", "veto", "limits.allowed_sessions, snapshot.session", "veto outside allowed sessions", "test_risk_engine.py::test_session_rule"),
    RuleDoc("data_quality", "veto", "data_quality", "veto when data is unusable", "test_risk_engine.py::test_unusable_data_blocks"),
    RuleDoc("account_fresh", "veto", "account.as_of, now", "veto when stale or from the future", "test_risk_engine.py::test_stale_account_blocks"),
    RuleDoc("currency", "veto", "account.currency, spec.currency", "veto on mismatch (no FX)", "test_risk_engine.py::test_currency_mismatch_blocks"),
    RuleDoc("daily_loss_cap", "veto", "account P&L, day_start_balance", "veto at the cap", "test_risk_engine.py::test_daily_loss_cap_boundary"),
    RuleDoc("weekly_loss_cap", "veto", "performance.week_pnl", "veto at the cap", "test_risk_engine.py::test_weekly_loss_cap"),
    RuleDoc("drawdown_cap", "veto + pause", "performance.peak_equity", "veto and pause_strategy", "test_risk_engine.py::test_drawdown_cap_pauses_the_strategy"),
    RuleDoc("order_rate", "veto", "performance.orders_last_minute", "veto at the rate limit", "test_risk_engine.py::test_order_rate_limit"),
    RuleDoc("broker_breaker", "veto", "performance.breaker_open", "veto while open", "test_risk_engine.py::test_broker_breaker"),
    RuleDoc("opposite_position", "veto", "positions", "veto unless reversal allowed", "test_risk_engine.py::test_opposite_position"),
    RuleDoc("max_open_positions", "veto", "positions", "veto at the cap", "test_risk_engine.py::test_exposure_caps"),
    RuleDoc("positions_per_instrument", "veto", "positions", "veto at the cap", "test_risk_engine.py::test_exposure_caps"),
    RuleDoc("positions_per_direction", "veto", "positions", "veto at the cap", "test_risk_engine.py::test_exposure_caps"),
    RuleDoc("correlation_group", "veto", "limits.correlation_groups", "veto at the group cap", "test_risk_engine.py::test_correlation_group_cap"),
    RuleDoc("news_blackout", "veto (auto only)", "events", "veto in a blackout; feed down fails OPEN with a note", "test_risk_engine.py::test_news_blackout_auto_only_and_feed_down_fails_open"),
    RuleDoc("product_type", "veto (Dhan)", "product_type", "veto if missing/not allowed", "test_risk_india_crypto.py::test_product_type_rules"),
    RuleDoc("mis_cutoff", "veto (Dhan MIS)", "now IST", "veto after the entry cutoff", "test_risk_india_crypto.py::test_mis_entry_cutoff"),
    RuleDoc("naked_option", "veto (options)", "spec.market_type, side", "veto unless enabled", "test_risk_india_crypto.py::test_naked_option_sale_blocked"),
    RuleDoc("circuit_limit", "veto (Dhan)", "circuit", "veto near circuit limits", "test_risk_india_crypto.py::test_circuit_limit_awareness"),
    RuleDoc("levels", "compute", "ATR, profile, advisory levels", "SL/TP on the tick grid, min reward:risk", "test_risk_levels.py::test_atr_levels_per_profile"),
    RuleDoc("stop_vs_spread", "veto", "stop distance, spread", "veto if stop < N x spread", "test_risk_engine.py::test_stop_inside_spread_is_vetoed"),
    RuleDoc("sizing", "compute", "equity, risk %, spec", "size rounded DOWN to the lot step", "test_risk_sizing.py::test_golden_sizing_per_venue"),
    RuleDoc("size_below_minimum", "veto", "sizing", "veto if even the minimum lot risks too much", "test_risk_engine.py::test_size_below_minimum_is_vetoed"),
    RuleDoc("margin", "reduce/veto", "account.free_margin, spec.margin_per_unit", "reduce to what margin affords", "test_risk_india_crypto.py::test_margin_limits_the_size"),
    RuleDoc("leverage", "reduce/veto", "limits.max_leverage, spec.max_leverage", "reduce to the leverage cap", "test_risk_india_crypto.py::test_leverage_cap_reduces_size"),
    RuleDoc("liquidation_guard", "veto (crypto)", "account_leverage, stop distance", "veto if the stop is beyond liquidation minus buffer", "test_risk_india_crypto.py::test_liquidation_guard"),
    RuleDoc("reduce_event/streak/budget", "reduce", "events, performance, daily loss", "size x reduce_factor (non-compounding)", "test_risk_engine.py::test_reductions_do_not_compound"),
    RuleDoc("confidence_gate", "gate", "signal.confidence, calibration", "auto needs floor AND calibrated, else manual confirm", "test_risk_engine.py::test_confidence_gate"),
)  # fmt: skip
