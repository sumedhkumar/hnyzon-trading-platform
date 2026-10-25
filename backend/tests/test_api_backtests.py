"""Backtests from the dashboard: a scratch database, the same pipeline, a stored report with the caveat; cached judgments repeat exactly."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from app.backtest.replay import LLM_BACKTEST_CAVEAT
from app.platform.db.session import Database
from tests.stack_rig import Rig, make_rig

WINDOW = {
    "start": "2026-01-06T07:00:00Z",
    "end": "2026-01-06T17:00:00Z",
}  # a Tuesday: London + New York


def params(**extra: Any) -> dict[str, Any]:
    return {
        "params": {
            **WINDOW,
            "signals": {"kind": "every_n_bars", "every_n_bars": 8, "direction": "buy"},
            **extra,
        }
    }


async def finished(rig: Rig, run_id: str) -> dict[str, Any]:
    await rig.stack.backtests.wait()
    return dict(await rig.get(f"/api/v1/backtests/{run_id}"))


async def test_a_backtest_runs_in_a_scratch_database_and_leaves_the_live_journal_alone(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        sid = await rig.setup_strategy()
        started = await rig.post("/api/v1/backtests", {"strategy_id": sid, **params()}, expect=202)
        assert started["status"] == "running" and started["caveat"] == LLM_BACKTEST_CAVEAT
        run = await finished(rig, started["id"])
        assert run["status"] == "done", run["error"]
        report = run["report"]
        assert (
            report["bars"] >= 38
            and report["triggers"] >= 4
            and report["decisions"] == report["triggers"]
        )
        assert (
            report["caveat"] == LLM_BACKTEST_CAVEAT
            and "Verify" in report["cost_note"]
            and len(report["fingerprint"]) == 64
        )
        assert any("confidence gate is treated as open" in a for a in report["assumptions"])
        assert report["cache"]["misses"] > 0 and report["cached_decisions"] == 0
        assert run["caveat"] == LLM_BACKTEST_CAVEAT
        # nothing leaked into the real journal, broker or notifications
        assert (await rig.get("/api/v1/decisions"))["items"] == [] and (
            await rig.get("/api/v1/positions")
        )["items"] == []
        listing = await rig.get("/api/v1/backtests")
        assert (
            listing["items"][0]["id"] == started["id"]
            and "decisions_detail" not in (listing["items"][0]["report"] or {})
            and listing["caveat"] == LLM_BACKTEST_CAVEAT
        )
        assert (await rig.get("/api/v1/backtests/caveats"))["llm_backtest"] == LLM_BACKTEST_CAVEAT


async def test_repeating_a_backtest_is_free_identical_and_labelled_as_cached(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        sid = await rig.setup_strategy()
        first = await finished(
            rig,
            (await rig.post("/api/v1/backtests", {"strategy_id": sid, **params()}, expect=202))[
                "id"
            ],
        )
        calls_after_first = len(rig.llm.requests)
        second = await finished(
            rig,
            (await rig.post("/api/v1/backtests", {"strategy_id": sid, **params()}, expect=202))[
                "id"
            ],
        )
        assert (
            second["status"] == "done" and len(rig.llm.requests) == calls_after_first
        )  # not one more model call
        assert second["report"]["fingerprint"] == first["report"]["fingerprint"]
        assert (
            second["report"]["cached_decisions"] == second["report"]["decisions"] > 0
            and second["report"]["cache"]["misses"] == 0
        )
        assert all(d["cached_judgment"] for d in second["report"]["decisions_detail"])
        fresh = await finished(
            rig,
            (
                await rig.post(
                    "/api/v1/backtests", {"strategy_id": sid, **params(use_cache=False)}, expect=202
                )
            )["id"],
        )
        assert (
            fresh["report"]["cached_decisions"] == 0 and len(rig.llm.requests) > calls_after_first
        )  # cache off => the model is asked again


async def test_requests_that_cost_money_or_cannot_be_trusted_are_refused_up_front(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path, llm_provider="anthropic") as rig:
        sid = await rig.setup_strategy()
        costly = await rig.post("/api/v1/backtests", {"strategy_id": sid, **params()}, expect=422)
        assert "will cost money" in costly["error"]["message"]
        ok = await rig.post(
            "/api/v1/backtests",
            {"strategy_id": sid, **params(confirm_llm_cost=True, max_llm_usd=0.5)},
            expect=202,
        )
        assert ok["status"] == "running"
        await rig.stack.backtests.wait()


async def test_oversized_backwards_and_unknown_requests_are_refused(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig2:
        sid = await rig2.setup_strategy()
        too_long = await rig2.post(
            "/api/v1/backtests",
            {
                "strategy_id": sid,
                "params": {"start": "2026-01-01T00:00:00Z", "end": "2026-06-01T00:00:00Z"},
            },
            expect=422,
        )
        assert "limit is 4000" in too_long["error"]["message"]
        backwards = await rig2.client.post(
            "/api/v1/backtests",
            json={
                "strategy_id": sid,
                "params": {"start": "2026-01-02T00:00:00Z", "end": "2026-01-01T00:00:00Z"},
            },
        )
        assert backwards.status_code == 422
        unknown = await rig2.client.post(
            "/api/v1/backtests",
            json={"strategy_id": "00000000-0000-0000-0000-000000000abc", **params()},
        )
        assert unknown.status_code == 422 and "unknown strategy" in unknown.text
        assert (
            await rig2.client.get("/api/v1/backtests/00000000-0000-0000-0000-000000000abc")
        ).status_code == 404


async def test_a_data_source_that_cannot_be_replayed_is_refused_with_the_way_out(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path, data_provider="demo-other") as rig:
        sid = await rig.setup_strategy()
        refused = await rig.post("/api/v1/backtests", {"strategy_id": sid, **params()}, expect=422)
        assert (
            "cannot be replayed" in refused["error"]["message"]
            and "HNYZON_REPLAY_DATA_DIR" in refused["error"]["message"]
        )


async def test_alert_lists_replay_exactly_the_given_signals(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        sid = await rig.setup_strategy()
        alerts = {
            "kind": "alerts",
            "alerts": [["2026-01-06T09:00:00Z", "buy"], ["2026-01-06T13:00:00Z", "sell"]],
        }
        run = await finished(
            rig,
            (
                await rig.post(
                    "/api/v1/backtests",
                    {"strategy_id": sid, "params": {**WINDOW, "signals": alerts}},
                    expect=202,
                )
            )["id"],
        )
        assert run["status"] == "done" and run["report"]["triggers"] == 2
        assert sorted(d["bar_time"][11:16] for d in run["report"]["decisions_detail"]) == [
            "08:45",
            "12:45",
        ]
        await asyncio.sleep(0)
