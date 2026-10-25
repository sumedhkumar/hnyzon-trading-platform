from __future__ import annotations

import asyncio
import os

from sqlalchemy.ext.asyncio import create_async_engine

from alembic import context
from app.platform.db.models import Base

config = context.config
target_metadata = Base.metadata


def _url() -> str:
    x = config.attributes.get("url") or context.get_x_argument(as_dictionary=True).get("url")
    url = (
        x
        or os.environ.get("HNYZON_MIGRATION_DATABASE_URL")
        or os.environ.get("HNYZON_DATABASE_URL")
        or "sqlite+aiosqlite:///./hnyzon.sqlite3"
    )
    return url


def run_migrations_offline() -> None:
    context.configure(
        url=_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        user_module_prefix="app.platform.db.types.",
    )
    with context.begin_transaction():
        context.run_migrations()


def _do_run(connection) -> None:  # type: ignore[no-untyped-def]
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        user_module_prefix="app.platform.db.types.",
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async() -> None:
    engine = create_async_engine(_url())
    async with engine.connect() as conn:
        await conn.run_sync(_do_run)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_async())
