"""Manual live smoke test for the Dhan provider. NEVER run in CI. Needs YOUR credentials.

    $env:DHAN_CLIENT_ID="..."; $env:DHAN_ACCESS_TOKEN="..."
    uv run python scripts/live_smoke_dhan.py [NSE:RELIANCE]

The Dhan fixtures in tests/fixtures/dhan are derived from the public docs, NOT from live responses;
run this once with a real token and compare the printed values with Dhan's web UI. If a field differs
from the fixtures, fix the parser AND the fixture together.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

from pydantic import SecretStr

from app.core.clock import SystemClock
from app.core.enums import Venue
from app.data.market_hours import MarketHours
from app.data.prompt import render_snapshot_block
from app.data.providers.dhan import SECRET_CLIENT, SECRET_TOKEN, DhanProvider
from app.data.snapshot import SnapshotBuilder
from app.platform.vault_local import LocalEncryptedVault, generate_key


async def main() -> None:
    client_id, token = os.environ.get("DHAN_CLIENT_ID"), os.environ.get("DHAN_ACCESS_TOKEN")
    if not client_id or not token:
        sys.exit("set DHAN_CLIENT_ID and DHAN_ACCESS_TOKEN first")
    symbol = sys.argv[1] if len(sys.argv) > 1 else "NSE:RELIANCE"
    vault = LocalEncryptedVault(
        Path(os.environ.get("TEMP", ".")) / "dhan-smoke.vault.json", SecretStr(generate_key())
    )
    await vault.put_secret(SECRET_CLIENT, client_id)
    await vault.put_secret(SECRET_TOKEN, token)
    clock = SystemClock()
    provider = DhanProvider(clock, vault)
    try:
        print("spec:", await provider.instrument_spec(symbol))
        snap = await SnapshotBuilder(provider, clock, MarketHours(), venue=Venue.DHAN).build(
            symbol, "M15"
        )
        print(render_snapshot_block(snap, max_candles=5))
    finally:
        await provider.aclose()


if __name__ == "__main__":
    asyncio.run(main())
