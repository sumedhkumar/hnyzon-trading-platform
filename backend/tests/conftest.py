from __future__ import annotations

import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.clock import FakeClock, SequentialIdGenerator
from app.core.config import Settings
from app.platform.db.session import Database
from tests.dbutil import migrate_up

# Tests are hermetic: a developer's .env (live news, FinBERT) must never reach the network from a test run.
Settings.model_config["env_file"] = None

APP_ROLE_PASSWORD = "app_pw"  # throwaway test-database credential


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def ids() -> SequentialIdGenerator:
    return SequentialIdGenerator(1000)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Postgres tests auto-skip locally with a clear reason; CI sets TEST_DATABASE_URL (mandatory)."""
    if os.environ.get("TEST_DATABASE_URL"):
        return
    skip = pytest.mark.skip(reason="TEST_DATABASE_URL not set (Postgres tests are mandatory in CI)")
    for item in items:
        if "postgres" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
async def sqlite_db(tmp_path: Path) -> AsyncIterator[Database]:
    """Fresh migrated SQLite file DB (the self-host edition's storage)."""
    url = f"sqlite+aiosqlite:///{(tmp_path / 't.sqlite3').as_posix()}"
    await migrate_up(url)
    db = Database(url)
    yield db
    await db.dispose()


@dataclass
class PgEnv:
    owner: Database  # superuser/owner: migrations, tamper tests
    app: Database  # hnyzon_app: non-owner, NOBYPASSRLS (what production uses)
    owner_url: str


@pytest.fixture
async def pg() -> AsyncIterator[PgEnv]:
    owner_url = os.environ["TEST_DATABASE_URL"]
    eng = create_async_engine(owner_url, isolation_level="AUTOCOMMIT")
    async with eng.connect() as c:
        await c.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        await c.execute(text("CREATE SCHEMA public"))
        await c.execute(
            text(
                "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='hnyzon_app') THEN "
                f"CREATE ROLE hnyzon_app LOGIN PASSWORD '{APP_ROLE_PASSWORD}' NOSUPERUSER NOBYPASSRLS; "
                "END IF; END $$"
            )
        )
    await eng.dispose()
    await migrate_up(owner_url)
    app_url = make_url(owner_url).set(username="hnyzon_app", password=APP_ROLE_PASSWORD)
    env = PgEnv(
        owner=Database(owner_url),
        app=Database(app_url.render_as_string(hide_password=False)),
        owner_url=owner_url,
    )
    yield env
    await env.owner.dispose()
    await env.app.dispose()
