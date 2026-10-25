"""Manual live smoke test for the Bybit public-data provider. NEVER run in CI.

    uv run python scripts/live_smoke_bybit.py [SYMBOL] [--testnet]

No API key is needed (public endpoints only). Prints a verified snapshot so a human can eyeball it
against the Bybit web UI.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

from app.core.clock import SystemClock
from app.core.enums import Venue
from app.data.market_hours import MarketHours
from app.data.prompt import render_snapshot_block
from app.data.providers.bybit import MAINNET, TESTNET, BybitProvider
from app.data.snapshot import SnapshotBuilder


async def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    symbol = args[0] if args else "BTCUSDT"
    clock = SystemClock()
    provider = BybitProvider(clock, base_url=TESTNET if "--testnet" in sys.argv else MAINNET)
    try:
        spec = await provider.instrument_spec(symbol)
        print(
            f"spec: tick={spec.tick_size} step={spec.lot_step} min={spec.min_qty} max_lev={spec.max_leverage}"
        )
        funding = await provider.funding(symbol)
        print(
            f"funding: rate={funding.rate} next={funding.next_funding_time:%Y-%m-%d %H:%M}Z every {funding.interval_minutes}m"
        )
        snap = await SnapshotBuilder(provider, clock, MarketHours(), venue=Venue.BYBIT).build(
            symbol, "M15"
        )
        print(render_snapshot_block(snap, max_candles=5))
    finally:
        await provider.aclose()


if __name__ == "__main__":
    asyncio.run(main())
