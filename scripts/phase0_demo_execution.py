"""Phase-0 demo for Modules 3-4: signal -> risk engine -> executor -> paper broker -> management -> reconcile -> kill switch.

    uv run python scripts/phase0_demo_execution.py

Runs entirely on the PAPER broker against a throwaway SQLite database (no network, no keys). Every step prints what
the system decided and WHY, then asserts the safety property it demonstrates, so a non-zero exit means a regression.
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.brokers.paper import Fault  # noqa: E402
from app.core.clock import FakeClock  # noqa: E402
from app.core.enums import RiskAction  # noqa: E402
from app.execution.outcomes import OutcomeRecorder  # noqa: E402
from app.execution.position_manager import PositionManager  # noqa: E402
from app.execution.reconciler import Reconciler  # noqa: E402
from app.platform.db.session import Database  # noqa: E402
from app.risk.engine import assess  # noqa: E402
from tests.dbutil import migrate_up  # noqa: E402
from tests.exec_rig import TENANT, ExecRig  # noqa: E402
from tests.risk_rig import limits, mt5_gold  # noqa: E402

D = Decimal


def step(title: str) -> None:
    print(f"\n=== {title}")


def check(ok: bool, message: str) -> None:
    print(("  PASS  " if ok else "  FAIL  ") + message)
    if not ok:
        raise SystemExit(1)


async def main() -> None:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        url = f"sqlite+aiosqlite:///{(Path(tmp) / 'demo.sqlite3').as_posix()}"
        await migrate_up(url)
        db = Database(url)
        clock = FakeClock()
        rig = await ExecRig(db, clock).setup()
        outcomes = OutcomeRecorder(db, clock, rig.ids)
        reconciler = Reconciler(rig.store, rig.registry, rig.executor, outcomes, clock)
        manager = PositionManager(rig.store, rig.executor, rig.registry, clock)

        step("1. The risk engine sizes a gold long (LLM proposes, code disposes)")
        decision = assess(mt5_gold(), limits("XAUUSD"))
        print(f"  action={decision.action.value} size={decision.size} entry={decision.entry_price} sl={decision.sl} "
              f"tp={decision.tp} risk={decision.risk_amount} ({decision.risk_pct_used}%)")  # fmt: skip
        for reason in decision.reasons[:4]:
            print(f"    - {reason.rule}: {reason.detail}")
        check(
            decision.action is not RiskAction.VETO and decision.sl is not None,
            "approved with a stop-loss and a size",
        )

        step("2. The executor places it once; a replay of the same decision is a duplicate")
        request = await rig.request(risk=decision, confirmed_by="user:demo")
        first = await rig.executor.execute(request)
        again = await rig.executor.execute(request)
        print(
            f"  first: {first.status} ({first.message}); replay: {again.status} ({again.message})"
        )
        check(
            first.status == "executed" and again.status == "duplicate",
            "exactly one order for one decision",
        )
        check(rig.broker.calls.count("place_order") == 1, "the broker saw exactly one place_order")

        step("3. A dropped connection after sending is resolved by lookup - never by re-sending")
        rig.broker.inject_fault(Fault.UNKNOWN_AFTER_SEND)
        lost = await rig.executor.execute(
            await rig.request(risk=decision, confirmed_by="user:demo")
        )
        print(f"  outcome: {lost.status} after {lost.attempts} lookup(s) - {lost.message}")
        check(lost.status == "executed", "the lost answer was recovered from the venue")
        check(
            rig.broker.calls.count("place_order") == 2,
            "two decisions => two orders, no duplicate from the retry",
        )

        step("4. Price runs +1R: partial profit and a break-even stop (stops only ever tighten)")
        rig.feed.set("XAUUSD", "2012.00", "2012.30")
        managed = await manager.run_once(TENANT)
        print(f"  reduced={managed.reduced} stops_moved={managed.stops_moved}")
        check(
            len(managed.reduced) == 2 and len(managed.stops_moved) == 2,
            "both positions banked half and moved to break-even",
        )
        repeat = await manager.run_once(TENANT)
        check(not repeat.reduced and not repeat.stops_moved, "one-shot management never repeats")

        step("5. The market comes back to the stop; the reconciler books the exits and outcomes")
        rig.feed.set("XAUUSD", "1999.00", "1999.30")
        await rig.broker.process()
        report = await reconciler.run_once(TENANT)
        print(
            f"  closed={report.positions_closed} mismatches={[m.kind for m in report.mismatches]}"
        )
        check(
            report.positions_closed == 2 and report.clean,
            "both exits recorded, nothing to alert on",
        )

        step("6. Kill switch: engage, flatten only system positions, block new entries")
        rig.feed.set("XAUUSD", "2000.00", "2000.30")
        live = await rig.executor.execute(
            await rig.request(risk=decision, confirmed_by="user:demo")
        )
        check(live.status == "executed", "a fresh position exists")
        sweep = await rig.executor.emergency_close(TENANT, reason="demo drill", actor="user:demo")
        print(f"  closed={list(sweep.summary.closed)} in {sweep.elapsed_seconds * 1000:.0f} ms")
        blocked = await rig.executor.execute(
            await rig.request(risk=decision, confirmed_by="user:demo")
        )
        print(f"  next order: {blocked.status} - {blocked.reasons[0] if blocked.reasons else ''}")
        check(
            blocked.status == "blocked" and not await rig.store.open_positions(TENANT),
            "flat, and nothing new may open",
        )

        step(
            "7. The same kind of intent on every adapter (paper + Bybit/Dhan/MT5 against their fake venues)"
        )
        from tests.test_broker_conformance import FACTORIES

        for name, factory in FACTORIES.items():
            h = await factory(FakeClock())
            order = await h.broker.place_order(await h.intent())
            (pos,) = await h.broker.positions()
            lifecycle = " -> ".join(["created", "sent", order.state.value])
            print(f"  {name:6} {lifecycle:28} client_id={order.client_order_id} position={pos.id} tags={list(pos.tags)} "
                  f"sl={pos.sl} tp={pos.tp}")  # fmt: skip
            check(
                pos.system_tagged and pos.sl is not None,
                f"{name}: filled, system-tagged, stop-loss attached at the venue",
            )
            close = getattr(h.broker, "aclose", None)
            if close is not None:
                await close()

        await db.dispose()
        print("\nPhase-0 execution demo: all safety checks passed.")


if __name__ == "__main__":
    asyncio.run(main())
