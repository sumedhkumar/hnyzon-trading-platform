"""FR-M6-11 (leverage / liquidation) and FR-M6-12 (India: product types, MIS cutoff, margin, circuits)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from app.core.enums import MarketType, RiskAction, Side, Venue
from app.risk.engine import assess
from app.risk.inputs import RiskInputs
from tests.risk_rig import (
    MASTER,
    account,
    bybit_btc,
    circuit,
    dhan_nifty,
    dhan_reliance,
    limits,
    perf,
    snapshot,
)

D = Decimal
REL = limits("NSE:RELIANCE")
NIFTY = limits("NSE:NIFTY-FUT")
BTC = limits("BTCUSDT")


def vetoes(d) -> set[str]:
    return {r.rule for r in d.reasons if r.outcome == "veto"}


def with_(i: RiskInputs, **kw: object) -> RiskInputs:
    return i.model_copy(update=kw)


def at_ist(hour: int, minute: int) -> datetime:
    return datetime(2026, 1, 5, hour, minute, tzinfo=UTC) - __import__("datetime").timedelta(
        hours=5, minutes=30
    )


def test_product_type_rules() -> None:
    assert assess(dhan_reliance(), REL).action is RiskAction.APPROVE
    assert vetoes(assess(dhan_reliance(product_type=None), REL)) == {
        "product_type"
    }  # missing -> blocked
    assert vetoes(assess(dhan_reliance(product_type="NRML"), REL)) == {
        "product_type"
    }  # equity cannot be NRML
    assert vetoes(
        assess(dhan_reliance(), limits("NSE:RELIANCE", allowed_product_types=("CNC",)))
    ) == {"product_type", "mis_cutoff"} - {"mis_cutoff"}
    assert vetoes(assess(dhan_reliance(product_type="CNC"), REL)) == set()
    gold = assess(__import__("tests.risk_rig", fromlist=["mt5_gold"]).mt5_gold(), limits("XAUUSD"))
    assert next(r for r in gold.reasons if r.rule == "product_type").detail.startswith(
        "not applicable"
    )


def test_mis_entry_cutoff() -> None:
    inputs = dhan_reliance(now=at_ist(14, 59))
    acct = inputs.account.model_copy(update={"as_of": inputs.now})  # type: ignore[union-attr]
    snap = inputs.snapshot.model_copy(update={"generated_at": inputs.now})  # type: ignore[union-attr]
    ok_ = assess(with_(inputs, account=acct, snapshot=snap), REL)
    assert ok_.action is RiskAction.APPROVE
    late = with_(
        inputs, now=at_ist(15, 0), account=acct.model_copy(update={"as_of": at_ist(15, 0)})
    )
    d = assess(late, REL)
    assert vetoes(d) == {"mis_cutoff"} and "15:00 IST" in next(
        r.detail for r in d.reasons if r.rule == "mis_cutoff"
    )
    cnc_late = with_(
        late, product_type="CNC"
    )  # delivery orders are not subject to the intraday cutoff
    assert assess(cnc_late, REL).action is RiskAction.APPROVE
    relaxed = limits("NSE:RELIANCE", mis_entry_cutoff_ist=__import__("datetime").time(15, 20))
    assert assess(late, relaxed).action is RiskAction.APPROVE


def test_naked_option_sale_blocked() -> None:
    spec = MASTER.resolve("NSE:NIFTY-FUT", Venue.DHAN).model_copy(
        update={"market_type": MarketType.OPTIONS}
    )
    sell = dhan_nifty(
        spec=spec, signal=dhan_nifty().signal.model_copy(update={"direction": Side.SELL})
    )
    assert vetoes(assess(sell, NIFTY)) == {"naked_option"}
    assert (
        assess(sell, limits("NSE:NIFTY-FUT", allow_naked_options=True)).action
        is not RiskAction.VETO
    )
    buy = dhan_nifty(spec=spec)  # buying an option has defined risk
    assert "naked_option" not in vetoes(assess(buy, NIFTY))
    futures_short = dhan_nifty(
        signal=dhan_nifty().signal.model_copy(update={"direction": Side.SELL})
    )
    assert (
        assess(futures_short, NIFTY).action is not RiskAction.VETO
    )  # a short FUTURE is not a naked option


def test_circuit_limit_awareness() -> None:
    near_upper = dhan_reliance(
        circuit=circuit("2610", "2905")
    )  # 2900.10 >= 2905 * 0.995 = 2890.475
    assert vetoes(assess(near_upper, REL)) == {"circuit_limit"}
    near_lower = dhan_reliance(circuit=circuit("2900", "3190"))
    assert vetoes(assess(near_lower, REL)) == {"circuit_limit"}
    assert assess(dhan_reliance(circuit=circuit("2610", "3190")), REL).action is RiskAction.APPROVE
    assert (
        assess(dhan_reliance(), REL).action is RiskAction.APPROVE
    )  # no circuit data: not applicable
    assert (
        assess(
            dhan_reliance(circuit=circuit("2610", "3190")),
            limits("NSE:RELIANCE", circuit_buffer_pct=D(0)),
        ).action
        is RiskAction.APPROVE
    )


def test_margin_limits_the_size() -> None:
    spec = MASTER.resolve("NSE:NIFTY-FUT", Venue.DHAN)
    plenty = assess(dhan_nifty(), NIFTY)
    assert plenty.size == 1 and any(
        r.rule == "margin" and r.outcome == "pass" for r in plenty.reasons
    )
    rich = account(
        Venue.DHAN, "INR", "6000000", free_margin="900000"
    )  # 1% = 60,000 -> 4.44 lots by risk
    d = assess(dhan_nifty(account=rich, performance=perf("6000000")), NIFTY)
    # risk allows 4 lots (60,000 / 13,500 = 4.4); 900,000 / 150,000 = 6 lots are affordable -> margin is not binding
    assert d.action is RiskAction.APPROVE and d.size == 4
    constrained = account(Venue.DHAN, "INR", "6000000", free_margin="320000")
    c = assess(dhan_nifty(account=constrained, performance=perf("6000000")), NIFTY)
    assert c.action is RiskAction.REDUCE and c.size == 2 and c.size_factor == D("0.5")
    assert any(r.rule == "margin" and r.outcome == "reduce" for r in c.reasons)
    broke = account(Venue.DHAN, "INR", "6000000", free_margin="100000")
    b = assess(dhan_nifty(account=broke, performance=perf("6000000")), NIFTY)
    assert (
        b.action is RiskAction.VETO
        and b.reasons[-1].rule == "margin"
        and "minimum size" in b.reasons[-1].detail
    )
    unknown = account(Venue.DHAN, "INR", "2000000")  # free margin not reported: fail closed
    u = assess(dhan_nifty(account=unknown), NIFTY)
    assert u.action is RiskAction.VETO and "free_margin" in u.reasons[-1].detail
    assert spec.margin_per_unit == D(150000)


def test_leverage_cap_reduces_size() -> None:
    free = assess(bybit_btc(), BTC)
    assert free.size == D("0.333") and any(
        r.rule == "leverage" and r.outcome == "pass" for r in free.reasons
    )
    d = assess(bybit_btc(), limits("BTCUSDT", max_leverage=D(2)))  # 10,000 x 2 / 80,000 = 0.25 BTC
    assert d.action is RiskAction.REDUCE and d.size == D("0.250")
    assert any(r.rule == "leverage" and r.outcome == "reduce" for r in d.reasons)
    tiny = account(
        Venue.BYBIT, "USDT", "100"
    )  # even the minimum 0.001 BTC (80 USDT) breaks 0.5x leverage
    v = assess(
        bybit_btc(account=tiny, performance=perf("100")), limits("BTCUSDT", max_leverage=D("0.5"))
    )
    assert v.action is RiskAction.VETO and v.reasons[-1].rule == "leverage"
    no_spec_cap = MASTER.resolve("BTCUSDT", Venue.BYBIT).model_copy(update={"max_leverage": None})
    assert assess(bybit_btc(spec=no_spec_cap), BTC).size == D(
        "0.333"
    )  # falls back to the limits' cap


def test_liquidation_guard() -> None:
    """100x on the venue: liquidation ~0.5% (400) away; usable distance = 80% = 320. ATR 200 -> stop 300 passes."""
    hot = limits("BTCUSDT", account_leverage=D(100), max_leverage=D(100))
    assert assess(bybit_btc(), hot).action is RiskAction.APPROVE
    wide = snapshot("BTCUSDT", "80000", "250", "0.1", "asia", None)  # stop 1.5 x 250 = 375 > 320
    d = assess(bybit_btc(snapshot=wide), hot)
    assert d.action is RiskAction.VETO and d.reasons[-1].rule == "liquidation_guard"
    assert "375" in d.reasons[-1].detail and "320" in d.reasons[-1].detail
    impossible = limits(
        "BTCUSDT", account_leverage=D(200), max_leverage=D(100), maintenance_margin_rate=D("0.005")
    )
    z = assess(bybit_btc(), impossible)  # 1/200 == mmr: liquidation at the entry price itself
    assert z.action is RiskAction.VETO and z.reasons[-1].rule == "liquidation_guard"
    assert (
        assess(
            bybit_btc(),
            limits(
                "BTCUSDT", account_leverage=D(100), max_leverage=D(100), liquidation_buffer_pct=D(0)
            ),
        ).action
        is RiskAction.APPROVE
    )


def test_non_crypto_instruments_skip_the_perp_checks() -> None:
    d = assess(dhan_reliance(), REL)
    assert not any(r.rule in ("leverage", "liquidation_guard") for r in d.reasons)


def test_liquidation_guard_boundary_is_inclusive() -> None:
    """Stop distance exactly equal to the safe distance is allowed (entry 80,000, 100x, 25% buffer: 300 == 300)."""
    exact = limits(
        "BTCUSDT", account_leverage=D(100), max_leverage=D(100), liquidation_buffer_pct=D(25)
    )
    assert assess(bybit_btc(), exact).action is RiskAction.APPROVE
    tighter = limits(
        "BTCUSDT", account_leverage=D(100), max_leverage=D(100), liquidation_buffer_pct=D("25.1")
    )
    v = assess(bybit_btc(), tighter)  # safe distance now 299.2 < 300
    assert v.action is RiskAction.VETO and v.reasons[-1].rule == "liquidation_guard"
