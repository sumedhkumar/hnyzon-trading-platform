"""FR-M8: metrics, calibration, recall, A/B, outcome sync, chain completeness, export - on synthetic and pipeline journals."""

from __future__ import annotations

import csv
import io
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from app.core.clock import FakeClock, SequentialIdGenerator
from app.core.enums import CalibrationStatus
from app.memory.analytics import ab_report, export_rows, to_csv, to_parquet
from app.memory.calibration import CalibrationConfig, CalibrationService, assess, curve
from app.memory.features import regime_features, summary_text
from app.memory.journal_check import check_chains
from app.memory.metrics import TradeRecord, compute, equity_curve, group_by, max_drawdown
from app.memory.recall import HashingEmbedder, TradeMemory, cosine, sync_outcomes
from app.platform.db import models as m
from app.platform.db.session import Database
from tests.memory_rig import STRATEGY, T0, TENANT, Seeder
from tests.pipe_rig import NOW, PipeRig

D = Decimal


def rec(
    r: str,
    *,
    hour: int = 8,
    hold: int = 60,
    strategy: str = "gold",
    session: str | None = "london",
    skills: tuple[str, ...] = (),
    instrument: str = "XAUUSD",
    day: int = 5,
) -> TradeRecord:
    opened = datetime(2026, 1, day, hour, 0, tzinfo=UTC)
    return TradeRecord(trade_id=str(uuid.uuid4()), strategy=strategy, instrument=instrument, direction="buy", opened_at=opened, closed_at=opened + timedelta(minutes=hold),
                       r=D(r), pnl=D(r) * 100, fees=D(1), session=session, skill_versions=skills)  # fmt: skip


# ---- metrics (hand-calculated) ---------------------------------------------------------------------------------------
def test_metrics_match_a_hand_calculation() -> None:
    trades = [
        rec("2", day=5),
        rec("-1", day=6),
        rec("1", day=7),
        rec("-1", day=8),
        rec("0.02", day=9),
    ]
    mt = compute(trades, min_sample=5)
    assert (mt.trades, mt.wins, mt.losses, mt.breakeven) == (5, 2, 2, 1)
    assert mt.win_rate == D("0.4000") and mt.expectancy_r == D(
        "0.2040"
    )  # (2 - 1 + 1 - 1 + 0.02) / 5
    assert (
        mt.avg_win_r == D("1.5000")
        and mt.avg_loss_r == D("-1.0000")
        and mt.profit_factor == D("1.5000")
    )  # 3 / 2
    assert (
        mt.max_drawdown_r == D("1.0000")
        and mt.total_r == D("1.0200")
        and mt.total_pnl == D("102.00")
        and mt.total_fees == D(5)
    )
    assert (
        mt.sharpe_like is not None
        and D("0.1") < mt.sharpe_like < D("0.3")
        and mt.avg_hold_seconds == 3600
        and mt.warnings == ()
    )


def test_edge_cases_are_explicit_not_errors() -> None:
    assert compute([]).warnings == ("no trades",) and compute([]).expectancy_r is None
    one = compute([rec("1")])
    assert (
        one.sharpe_like is None
        and one.profit_factor is None
        and one.avg_loss_r is None
        and "small sample" in one.warnings[0]
    )
    flat = compute([rec("1"), rec("1"), rec("1")], min_sample=3)
    assert (
        flat.sharpe_like is None and flat.profit_factor is None
    )  # zero variance / no losers: undefined, never infinity
    assert compute([rec("1"), rec("-1")], min_sample=1).as_dict()["expectancy_r"] == "0.0000"


def test_drawdown_is_peak_to_trough_in_r() -> None:
    assert max_drawdown([D(1), D(1), D(-3), D(2), D(-1)]) == D(3)
    assert (
        max_drawdown([D(1), D(1)]) == D(0)
        and max_drawdown([]) == D(0)
        and max_drawdown([D(-1), D(-1)]) == D(2)
    )


def test_grouping_by_hour_session_instrument_strategy_and_skill_version() -> None:
    trades = [
        rec("1", hour=8, session="london", skills=("a@1.0.0",)), rec("-1", hour=8, session="new_york", skills=("a@1.0.0", "b@1.0.0")),
        rec("2", hour=13, session=None, instrument="EURUSD", strategy="eur", skills=()),
    ]  # fmt: skip
    by_hour = group_by(trades, "hour", min_sample=1)
    assert set(by_hour) == {"08", "13"} and by_hour["08"].trades == 2
    assert set(group_by(trades, "session")) == {"london", "new_york", "unknown"} and set(
        group_by(trades, "instrument")
    ) == {"XAUUSD", "EURUSD"}
    by_skill = group_by(trades, "skill_version")
    assert (
        by_skill["a@1.0.0"].trades == 2
        and by_skill["b@1.0.0"].trades == 1
        and by_skill["none"].trades == 1
    )  # a trade counts under each skill it used
    assert (
        set(group_by(trades, "strategy")) == {"gold", "eur"}
        and set(group_by(trades, "direction")) == {"buy"}
        and set(group_by(trades, "ai_reviewed")) == {"ai"}
    )
    with pytest.raises(KeyError, match="unknown grouping"):
        group_by(trades, "moon_phase")


def test_the_equity_curve_accumulates_in_close_order() -> None:
    pts = equity_curve([rec("1", day=7), rec("2", day=5), rec("-0.5", day=6)])
    assert [r for _, r, _ in pts] == [D("2.0000"), D("1.5000"), D("2.5000")] and pts[-1][2] == D(
        250
    )


# ---- calibration -----------------------------------------------------------------------------------------------------
def pairs_like(rates: dict[int, tuple[int, int]]) -> list[tuple[int, bool]]:
    """{confidence: (wins, losses)} -> (confidence, won) pairs."""
    return [(c, True) for c, (w, _) in rates.items() for _ in range(w)] + [
        (c, False) for c, (_, n) in rates.items() for _ in range(n)
    ]


def test_a_well_calibrated_book_is_calibrated() -> None:
    good = pairs_like(
        {55: (13, 12), 65: (15, 10), 75: (19, 6), 85: (21, 4)}
    )  # win rates .52 .60 .76 .84
    result = assess(good)
    assert (
        result.status is CalibrationStatus.CALIBRATED
        and result.samples == 100
        and result.ece is not None
        and result.ece <= D("0.10")
    )
    assert (
        [b.lo for b in result.buckets] == [50, 60, 70, 80]
        and result.brier is not None
        and "within" in result.reason
    )


def test_overconfidence_is_not_calibration() -> None:
    over = pairs_like({85: (12, 28), 75: (11, 29)})  # claims 80% wins, realises 30%
    r = assess(over)
    assert (
        r.status is CalibrationStatus.NOT_CALIBRATED
        and r.ece is not None
        and r.ece > D("0.4")
        and "exceeds the tolerance" in r.reason
    )


def test_too_few_trades_or_no_variation_cannot_be_calibrated() -> None:
    assert assess([]).reason == "no closed AI-reviewed trades yet" and assess([]).ece is None
    few = assess(pairs_like({65: (5, 5)}))
    assert few.status is CalibrationStatus.NOT_CALIBRATED and "only 10 trades" in few.reason
    flat = assess(pairs_like({65: (20, 20)}))
    assert flat.status is CalibrationStatus.NOT_CALIBRATED and "barely varies" in flat.reason
    relaxed = assess(
        pairs_like({65: (20, 20)}),
        CalibrationConfig(min_samples=10, min_buckets=1, tolerance=D("0.5")),
    )
    assert relaxed.status is CalibrationStatus.CALIBRATED


def test_curve_buckets_edge_confidences() -> None:
    buckets = curve([(0, False), (9, False), (10, True), (99, True), (100, True)], 10)
    assert [(b.lo, b.n) for b in buckets] == [(0, 2), (10, 1), (90, 2)]


# ---- features and recall ---------------------------------------------------------------------------------------------
def test_features_are_enumerated_tokens_only() -> None:
    from tests.test_agents import event, snapshot

    f = regime_features(snapshot(), event(), profile="intraday", confidence=78, skills=("b", "a"))
    assert (
        f["confidence"] == "70s"
        and f["skills"] == "a,b"
        and f["direction"] == "buy"
        and f["session"] == "london"
    )
    assert (
        f["volatility"] in ("low", "normal", "high")
        and f["trend"] in ("up", "down", "mixed", "unknown")
        and f["rsi"] in ("oversold", "mid", "overbought")
    )
    text = summary_text(f)
    assert text.startswith("XAUUSD M15 buy |") and "ignore" not in text
    assert (
        regime_features(
            snapshot().model_copy(update={"candles": (), "indicators": ()}),
            event(None),
            profile="x",
        )["trend"]
        == "unknown"
    )


def test_the_embedder_is_deterministic_and_similar_text_is_closer() -> None:
    e = HashingEmbedder()
    a, b, c = (
        e.embed("XAUUSD M15 buy | session=london trend=up"),
        e.embed("XAUUSD M15 buy | session=london trend=up"),
        e.embed("BTCUSDT H4 sell | session=asia trend=down"),
    )
    assert a == b and abs(cosine(a, a) - 1) < 1e-9 and cosine(a, b) > cosine(a, c)
    assert e.embed("") == [0.0] * 128


@pytest.fixture
async def seeded(sqlite_db: Database) -> Seeder:
    seeder = Seeder(sqlite_db)
    await seeder.base()
    return seeder


async def test_recall_returns_the_most_similar_past_trades_with_outcomes(
    seeded: Seeder, sqlite_db: Database
) -> None:
    from tests.test_agents import event, snapshot

    embedder = HashingEmbedder()
    snap, ev = snapshot(), event()
    ev = ev.model_copy(update={"tenant_id": TENANT, "strategy_id": STRATEGY})
    same = summary_text(regime_features(snap, ev, profile="any"))
    other = "BTCUSDT H4 sell | session=asia volatility=high trend=down rsi=oversold profile=swing confidence=60s skills=none"
    a, b, c = await seeded.trade(r="2"), await seeded.trade(r="-1"), await seeded.trade(r="1")
    async with sqlite_db.session(TENANT) as s:
        for did, text, outcome, r in (
            (a, same, "win", D(2)),
            (b, other, "loss", D(-1)),
            (c, same, None, None),
        ):
            s.add(m.TradeMemoryRow(id=uuid.uuid4(), tenant_id=TENANT, decision_id=did, strategy_id=STRATEGY, instrument="XAUUSD" if text == same else "BTCUSDT", summary=text,
                                   embedding=embedder.embed(text), outcome=outcome, r_multiple=r, created_at=T0))  # fmt: skip
    memory = TradeMemory(sqlite_db)
    recalled = await memory.recall(ev, snap, 5)
    assert [r.outcome for r in recalled] == [
        "win",
        "loss",
    ]  # the open trade (no outcome yet) is never recalled
    assert (
        recalled[0].similarity > recalled[1].similarity
        and "[decision " in recalled[0].summary
        and recalled[0].r_multiple == D(2)
    )
    assert (
        len(await memory.recall(ev, snap, 1)) == 1
        and await memory.recall(ev, snap, 0) == ()
        and memory.embedder is not None
    )


async def test_outcomes_are_attached_to_summaries_including_the_ones_the_ai_skipped(
    seeded: Seeder, sqlite_db: Database
) -> None:
    taken = await seeded.trade(r="2")
    skipped = await seeded.declined(baseline_r="-1.0")
    async with sqlite_db.session(TENANT) as s:
        for did in (taken, skipped):
            s.add(
                m.TradeMemoryRow(
                    id=uuid.uuid4(),
                    tenant_id=TENANT,
                    decision_id=did,
                    strategy_id=STRATEGY,
                    instrument="XAUUSD",
                    summary="x",
                    embedding=[0.0],
                    created_at=T0,
                )
            )
    assert (
        await sync_outcomes(sqlite_db, TENANT) == 2 and await sync_outcomes(sqlite_db, TENANT) == 0
    )  # idempotent
    from sqlalchemy import select

    async with sqlite_db.session(TENANT) as s:
        rows = {r.decision_id: r for r in (await s.execute(select(m.TradeMemoryRow))).scalars()}
    assert (
        rows[taken].outcome == "win"
        and rows[skipped].outcome == "skipped_loss"
        and rows[skipped].r_multiple == D(-1)
    )


# ---- A/B and skipped-trade analysis --------------------------------------------------------------------------------------
def test_ab_says_when_the_ai_helped_and_when_samples_are_too_small() -> None:
    ai = [rec("2"), rec("1"), rec("-1")] * 12
    baseline = [rec("1"), rec("-1"), rec("-1")] * 16
    declined = [rec("-1")] * 8 + [rec("2")] * 2
    report = ab_report(ai, baseline, declined)
    assert (
        report.delta_expectancy_r is not None
        and report.delta_expectancy_r > 0
        and "better" in report.summary
        and "small samples" not in report.summary
    )
    assert (
        report.skipped.n,
        report.skipped.avoided_losers,
        report.skipped.missed_winners,
        report.skipped.net_r_saved,
    ) == (10, 8, 2, D(4))
    assert "saved 4 R" in report.skipped.verdict()
    thin = ab_report([rec("1")] * 3, [rec("-1")] * 3, [])
    assert (
        "small samples" in thin.summary
        and thin.skipped.verdict() == "the AI has not skipped any resolved trade yet"
    )
    worse = ab_report([rec("-1")] * 40, [rec("1")] * 40, [rec("2")] * 5)
    assert "worse" in worse.summary and "cost 10 R" in worse.skipped.verdict()
    assert ab_report([], [], []).summary == "not enough closed trades on both sides to compare"
    assert "equal" in ab_report([rec("1")] * 40, [rec("1")] * 40, []).summary


async def test_fifty_synthetic_trades_produce_metrics_calibration_ab_equity_and_costs_through_the_api(
    seeded: Seeder, sqlite_db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Module 6 DoD: after 50 closed trades the analytics API returns calibration curve + A/B table + metrics."""
    import app.api.deps as deps
    from app.api.main import create_app
    from app.core.config import load_settings

    await seeded.fifty_trades()
    app = create_app(load_settings(single_tenant=True), db=sqlite_db, bootstrap=False)
    monkeypatch.setattr(deps, "default_tenant_id", lambda name="default": TENANT)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client,
    ):
        metrics = (
            await client.get("/api/v1/analytics/metrics", params={"strategy_id": str(STRATEGY)})
        ).json()["groups"]["all"]
        assert (
            metrics["trades"] == 50
            and metrics["warnings"] == []
            and metrics["profit_factor"] is not None
        )
        caveats = (await client.get("/api/v1/analytics/caveats")).json()
        assert (
            "simulations, not evidence" in caveats["llm_backtest"] and "Verify" in caveats["costs"]
        )
        by_session = (
            await client.get("/api/v1/analytics/metrics", params={"group": "session"})
        ).json()["groups"]
        assert (
            set(by_session) == {"london", "new_york"}
            and sum(g["trades"] for g in by_session.values()) == 50
        )
        by_skill = (
            await client.get("/api/v1/analytics/metrics", params={"group": "skill_version"})
        ).json()["groups"]
        assert by_skill["smc-intraday@1.0.0"]["trades"] == 50
        assert (
            await client.get("/api/v1/analytics/metrics", params={"group": "moon"})
        ).status_code == 422
        assert (
            await client.get("/api/v1/analytics/metrics", params={"strategy_id": str(uuid.uuid4())})
        ).status_code == 404

        cal = (
            await client.get(
                "/api/v1/analytics/calibration",
                params={"strategy_id": str(STRATEGY), "recompute": "true"},
            )
        ).json()
        assert (
            cal["samples"] == 50
            and len(cal["buckets"]) == 4
            and cal["status"] in ("calibrated", "not_calibrated")
            and cal["ece"] is not None
        )
        ab = (
            await client.get("/api/v1/analytics/ab", params={"strategy_id": str(STRATEGY)})
        ).json()
        assert (
            ab["ai_filtered"]["trades"] == 50
            and ab["rules_only"]["trades"] == 50 + 12
            and ab["skipped"]["n"] == 12
            and ab["skipped"]["avoided_losers"] == 8
        )
        assert ab["delta_expectancy_r"] is not None and ab["summary"]
        eq = (
            await client.get("/api/v1/analytics/equity", params={"strategy_id": str(STRATEGY)})
        ).json()["points"]
        assert len(eq) == 50 and eq == sorted(eq, key=lambda p: p["t"])
        costs = (await client.get("/api/v1/analytics/costs")).json()
        assert (
            costs["decisions"] == 62
            and costs["executed_trades"] == 50
            and costs["per_r_earned_usd"] is None
        ) or Decimal(costs["per_r_earned_usd"]) == 0
        health = (await client.get("/api/v1/analytics/journal-health")).json()
        assert health["total"] == 62 and health["percent"] >= 95.0
        csv_text = (await client.get("/api/v1/analytics/export.csv")).text
        rows = list(csv.DictReader(io.StringIO(csv_text)))
        assert (
            len(rows) == 62
            and rows[0]["strategy"] == "gold"
            and {"decision_id", "r_multiple", "skill_versions"} <= set(rows[0])
        )
        empty = (
            await client.get("/api/v1/analytics/calibration", params={"strategy_id": str(STRATEGY)})
        ).json()
        assert empty["status"] == cal["status"]


async def test_calibration_status_is_stored_audited_and_feeds_the_risk_input_source(
    seeded: Seeder, sqlite_db: Database, clock: FakeClock
) -> None:
    svc = CalibrationService(
        sqlite_db, clock, SequentialIdGenerator(70_000), CalibrationConfig(min_samples=30)
    )
    assert (
        await svc.status(TENANT, STRATEGY) is CalibrationStatus.NOT_CALIBRATED
    )  # never computed => not calibrated
    await seeded.fifty_trades()
    first = await svc.recompute(TENANT, STRATEGY)
    assert (await svc.status(TENANT, STRATEGY)) is first.status
    clock.advance(hours=1)
    await svc.recompute(TENANT, STRATEGY)
    latest = await svc.latest(TENANT, STRATEGY)
    assert latest is not None and latest.samples == 50 and "reason" in latest.config
    from sqlalchemy import select

    async with sqlite_db.session(TENANT) as s:
        changes = (
            (
                await s.execute(
                    select(m.AuditLogRow).where(
                        m.AuditLogRow.action == "calibration.status_changed"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(changes) == 1  # only the first computation changed the status


async def test_breakeven_trades_and_declined_decisions_do_not_distort_calibration(
    seeded: Seeder, sqlite_db: Database, clock: FakeClock
) -> None:
    await seeded.trade(r="0.01")  # breakeven: no information about confidence
    await seeded.declined(baseline_r="1")
    svc = CalibrationService(sqlite_db, clock, SequentialIdGenerator(80_000))
    assert await svc.pairs(TENANT, STRATEGY) == []


# ---- export -----------------------------------------------------------------------------------------------------------------------
async def test_export_neutralises_spreadsheet_formulas_and_supports_since(
    seeded: Seeder, sqlite_db: Database
) -> None:
    await seeded.trade(r="1", at=T0)
    await seeded.trade(r="-1", at=T0 + timedelta(days=2))
    assert (
        len(await export_rows(sqlite_db, TENANT)) == 2
        and len(await export_rows(sqlite_db, TENANT, T0 + timedelta(days=1))) == 1
    )
    rows = [
        {
            "decision_id": '=HYPERLINK("http://evil")',
            "strategy": "+cmd",
            "instrument": "-1",
            "block_reason": "-SUM(A1)",
            "take": True,
            "created_at": "@x",
        }
    ]
    parsed = next(iter(csv.DictReader(io.StringIO(to_csv(rows)))))
    assert (
        parsed["decision_id"].startswith("'=")
        and parsed["strategy"].startswith("'+")
        and parsed["created_at"].startswith("'@")
    )
    assert parsed["instrument"] == "-1" and parsed["block_reason"].startswith(
        "'-S"
    )  # plain negative numbers stay numbers


def test_parquet_is_optional(tmp_path) -> None:  # type: ignore[no-untyped-def]
    wrote = to_parquet([{"a": 1, "b": None}], str(tmp_path / "x.parquet"))
    assert wrote in (True, False)


# ---- chain completeness ---------------------------------------------------------------------------------------------------------
@pytest.fixture
async def rig(sqlite_db: Database, clock: FakeClock) -> PipeRig:
    clock.set(NOW)
    return await PipeRig(sqlite_db, clock).setup()


async def test_pipeline_decisions_have_complete_reason_chains(rig: PipeRig) -> None:
    from tests.pipe_rig import TENANT as PT

    for _ in range(3):
        await rig.pipeline.process(await rig.event(), rig.ctx())
    rig.llm.fail["technical"] = rig.llm.fail["sentiment"] = rig.llm.fail["chart"] = rig.llm.fail[
        "macro"
    ] = __import__("app.llm.errors", fromlist=["LLMUnavailable"]).LLMUnavailable("x")
    await rig.pipeline.process(await rig.event(), rig.ctx())
    await rig.set_config({})
    await rig.pipeline.process(await rig.event(), rig.ctx())
    report = await check_chains(rig.db, PT)
    assert report.total == 5 and report.percent == 100.0, report.incomplete


async def test_missing_evidence_is_reported_per_decision(
    seeded: Seeder, sqlite_db: Database
) -> None:
    good = await seeded.trade(r="1")
    bad = await seeded.trade(r="1", evidence=False)
    report = await check_chains(sqlite_db, TENANT)
    assert (report.total, report.complete, report.percent) == (2, 1, 50.0)
    ((did, missing),) = report.incomplete
    assert did == bad and did != good
    assert {"context_hash", "risk_decision", "approving_risk_decision"} <= set(missing)
    assert (
        await check_chains(sqlite_db, TENANT, T0 + timedelta(days=1))
    ).percent == 100.0  # nothing in range => vacuously complete
