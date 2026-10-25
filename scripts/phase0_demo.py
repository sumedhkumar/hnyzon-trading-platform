"""Phase 0 exit demo (PRD section 9): one alert, a stored reason chain and baseline, and the same order idea placed through every venue adapter.

    uv run python scripts/phase0_demo.py

Part 1 sends ONE TradingView-style alert through the real application (webhook -> data -> analysts -> judge -> risk engine) on the paper broker and prints the
stored reason chain, the risk decision and the rules-only baseline.
Part 2 sizes the same idea for each venue with the risk engine, checks the size against an independent hand calculation, then places an order through the
Paper, MT5 (fixture), Dhan (sandbox fixture) and Bybit (testnet fixture) adapters and shows that each is filled, tagged as ours and carries its stops.

Honest limits: the MT5/Dhan/Bybit venues are stateful fixtures built from the vendors' documentation, not the real terminals or sandboxes (no accounts here);
the model is scripted. Every step asserts what it shows, so a non-zero exit means a regression.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from decimal import ROUND_DOWN, Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

from app.core.clock import FakeClock  # noqa: E402
from app.core.enums import OrderState, Side  # noqa: E402
from app.platform.db.session import Database  # noqa: E402
from app.risk.engine import assess  # noqa: E402
from tests.dbutil import migrate_up  # noqa: E402
from tests.risk_rig import bybit_btc, dhan_reliance, limits, mt5_gold  # noqa: E402
from tests.stack_rig import Rig, make_rig  # noqa: E402
from tests.test_broker_conformance import FACTORIES  # noqa: E402

D = Decimal


def check(ok: bool, message: str) -> None:
    print(("  PASS  " if ok else "  FAIL  ") + message)
    if not ok:
        raise SystemExit(1)


def round_down(value: Decimal, step: str) -> Decimal:
    return (value / D(step)).to_integral_value(rounding=ROUND_DOWN) * D(step)


async def part1(rig: Rig) -> None:
    print("\n=== Part 1. One alert through the real application (paper broker)")
    await rig.put(
        "/api/v1/settings/limits",
        {"changes": {"allowed_instruments": ["XAUUSD"], "allowed_sessions": []}},
        expect=200,
    )
    created = await rig.post(
        "/api/v1/strategies",
        {"name": "gold-intraday", "instrument": "XAUUSD", "timeframe": "M15"},
        expect=201,
    )
    sid = created["id"]
    await rig.post("/api/v1/skills/seed-library", {}, expect=200)
    await rig.post(f"/api/v1/strategies/{sid}/skills", {"slug": "smc-intraday"}, expect=200)
    await rig.post(f"/api/v1/strategies/{sid}/state", {"to": "paper"}, expect=200)
    credential = (
        await rig.client.post(
            "/api/v1/webhook-credentials", json={"label": "tradingview", "mode": "token"}
        )
    ).json()
    alert = {
        "strategy": sid,
        "ticker": "OANDA:XAUUSD",
        "interval": "15",
        "action": "buy",
        "time": rig.clock.now().isoformat(),
    }
    ack = await rig.client.post(
        f"/api/v1/webhooks/{credential['credential_id']}",
        json=alert,
        headers={"X-Hnyzon-Token": credential["secret"]},
    )
    check(ack.status_code in (200, 202), f"webhook acknowledged ({ack.status_code})")
    from uuid import UUID

    from app.triggers.queue import TriggerJob
    from tests.stack_rig import TENANT

    await rig.stack.runtime.dispatcher.handle(TriggerJob(TENANT, UUID(ack.json()["trigger_id"])))
    decision = await rig.latest_decision()
    stages = [line["stage"] for line in decision["reason_chain"]]
    for line in decision["reason_chain"]:
        print(f"    [{line['stage']:9}] {line['text'][:110]}")
    check(
        {"data", "context", "analysts", "judge", "risk"} <= set(stages),
        "reason chain covers data, context, analysts, judge and risk",
    )
    check(
        decision["risk"]["action"] in ("approve", "reduce") and bool(decision["risk"]["sl"]),
        f"risk engine sized it: {decision['risk']['size']} lots, stop {decision['risk']['sl']}",
    )
    check(
        decision["execute"]["can_execute"] is True
        and decision["status"] == "awaiting_confirmation",
        "it waits for a person to confirm (manual mode is the default)",
    )
    done = await rig.post(f"/api/v1/decisions/{decision['id']}/confirm", {}, expect=200)
    check(
        done["status"] == "executed",
        "after confirmation the order went through the executor to the paper broker",
    )
    baselines = await rig.get("/api/v1/analytics/ab")
    check("summary" in baselines, f"A/B view is live: {baselines['summary']}")


async def part2() -> None:
    print("\n=== Part 2. Sizing by hand, then the same idea through every venue adapter")
    cases = [
        (
            "MT5 gold",
            assess(mt5_gold(), limits("XAUUSD")),
            D(10_000) * D("0.01") / (D(100) * D("1.5") * D("5.5")),
            "0.01",
        ),
        (
            "Dhan RELIANCE",
            assess(dhan_reliance(), limits("NSE:RELIANCE")),
            D(1_000_000) * D("0.01") / (D("1.5") * D(12)),
            "1",
        ),
        (
            "Bybit BTCUSDT",
            assess(bybit_btc(), limits("BTCUSDT")),
            D(10_000) * D("0.01") / (D("1.5") * D(200)),
            "0.001",
        ),
    ]
    for name, decision, raw, step in cases:
        expected = round_down(raw, step)
        print(
            f"    {name}: engine {decision.size}, hand calculation {raw:.4f} rounded down to the {step} step = {expected}"
        )
        check(decision.size == expected, f"{name} sizing matches the hand calculation")
    for venue, factory in sorted(FACTORIES.items()):
        harness = await factory(FakeClock())
        intent = await harness.intent(Side.BUY)
        order = await harness.broker.place_order(intent)
        (position,) = await harness.broker.positions()
        check(
            order.state in (OrderState.FILLED, OrderState.PARTIAL)
            and position.system_tagged
            and position.sl is not None
            and position.tp is not None,
            f"{venue}: filled {order.filled_qty} {harness.instrument}, tagged as ours, stop {position.sl} / target {position.tp}",
        )
        again = await harness.broker.place_order(intent)
        check(
            again.client_order_id == order.client_order_id
            and len(await harness.broker.positions()) == 1,
            f"{venue}: sending the same intent twice created no second position",
        )
        close = getattr(harness.broker, "aclose", None)
        if close is not None:
            await close()


async def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        url = f"sqlite+aiosqlite:///{(Path(tmp) / 'demo.sqlite3').as_posix()}"
        await migrate_up(url)
        db = Database(url)
        try:
            async with make_rig(db, Path(tmp)) as rig:
                await part1(rig)
            await part2()
        finally:
            await db.dispose()
    print("\nPhase 0 exit demo: all checks passed")


if __name__ == "__main__":
    asyncio.run(main())
