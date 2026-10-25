"""Cost report: ``python -m app.llm.report [--tenant UUID] [--days N]`` prints per-run LLM totals (FR-M3-08)."""

from __future__ import annotations

import argparse
import asyncio
import uuid
from datetime import timedelta

from app.core.clock import SystemClock, UuidGenerator
from app.core.config import load_settings
from app.llm.accounting import UsageStore, per_run_report, render_report
from app.platform.bootstrap import default_tenant_id
from app.platform.db.session import Database


async def _run(tenant: uuid.UUID, days: int) -> str:
    settings = load_settings()
    clock = SystemClock()
    db = Database(settings.database_url)
    try:
        runs = await per_run_report(
            UsageStore(db, clock, UuidGenerator()), tenant, clock.now() - timedelta(days=days)
        )
    finally:
        await db.dispose()
    return render_report(runs)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.llm.report")
    parser.add_argument(
        "--tenant",
        type=uuid.UUID,
        default=None,
        help="tenant id (defaults to the single-tenant default)",
    )
    parser.add_argument("--days", type=int, default=1)
    args = parser.parse_args(argv)
    tenant = args.tenant or default_tenant_id(load_settings().default_tenant_name)
    print(asyncio.run(_run(tenant, args.days)))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
