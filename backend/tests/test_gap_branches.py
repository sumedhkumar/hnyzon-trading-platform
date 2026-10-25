"""Gap closure: error/edge branches that earlier suites did not exercise."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import make_transient_to_detached

from app.api.main import create_app
from app.core.clock import FakeClock, SequentialIdGenerator
from app.core.config import load_settings
from app.core.errors import ConfigError, TenantContextError
from app.core.models.ops import Tick
from app.platform import audit
from app.platform.bootstrap import default_tenant_id
from app.platform.db import ddl
from app.platform.db import models as m
from app.platform.db.session import Database
from app.platform.db.types import DecimalType, UtcDateTime
from tests import builders as b
from tests.dbutil import seed_chain, u

A, B = u(9001), u(9002)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    for k in list(os.environ):
        if k.startswith("HNYZON_"):
            monkeypatch.delenv(k)


# ---- models -----------------------------------------------------------------------------------
def test_negative_volume_and_nan_money_rejected() -> None:
    with pytest.raises(ValidationError):
        b.candle(volume="-1")
    with pytest.raises(ValidationError):
        b.verdict(advisory_levels={"entry": "NaN"})


def test_tick_spread() -> None:
    t = Tick(instrument="XAUUSD", bid=Decimal("2000.0"), ask=Decimal("2000.3"), time=b.T0)
    assert t.spread == Decimal("0.3")


# ---- config -----------------------------------------------------------------------------------
def test_config_file_must_be_a_mapping(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    f = tmp_path / "bad.yaml"
    f.write_text("- just\n- a list\n")
    monkeypatch.setenv("HNYZON_CONFIG_FILE", str(f))
    with pytest.raises(ConfigError, match="mapping"):
        load_settings()


def test_otel_endpoint_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HNYZON_OTEL_ENDPOINT", "http://c:4318/v1/traces")
    assert load_settings().otel_endpoint == "http://c:4318/v1/traces"


# ---- DDL / types ------------------------------------------------------------------------------
def test_app_role_name_is_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HNYZON_APP_ROLE", "evil'; DROP TABLE x;--")
    with pytest.raises(ValueError, match="HNYZON_APP_ROLE"):
        ddl.app_role()
    monkeypatch.setenv("HNYZON_APP_ROLE", "svc_app")
    assert ddl.app_role() == "svc_app"
    assert "svc_app" in "\n".join(ddl.pg_grants_up(select_insert_all_tables=True))


async def test_null_naive_and_nonfinite_values_at_the_type_layer(
    sqlite_db: Database, clock: FakeClock
) -> None:
    dialect = sqlite_db.engine.dialect
    assert UtcDateTime().process_bind_param(None, dialect) is None
    assert UtcDateTime().process_result_value(None, dialect) is None
    assert DecimalType().process_result_value(None, dialect) is None
    with pytest.raises(ValueError, match="naive"):
        UtcDateTime().process_bind_param(datetime(2026, 1, 1), dialect)
    with pytest.raises(ValueError, match="non-finite"):
        DecimalType().process_bind_param(Decimal("NaN"), dialect)
    assert DecimalType().process_bind_param(5, dialect) == "5"  # ints accepted, exact

    async with sqlite_db.session(A) as s:  # NULL columns round-trip as None
        s.add(m.Tenant(id=A, name="a", created_at=clock.now()))
        await s.flush()
        ids = await seed_chain(s, A, 100)
        s.add(
            m.BaselineResultRow(id=u(5), tenant_id=A, decision_id=ids["decision"], would_take=False)
        )
    async with sqlite_db.session(A) as s:
        row = (await s.execute(select(m.BaselineResultRow))).scalar_one()
        assert (row.size, row.sl, row.tp, row.pnl) == (None, None, None, None)


# ---- tenant guard edges -----------------------------------------------------------------------
async def test_unscoped_admin_session_can_write_and_sees_all_tenants(
    sqlite_db: Database, clock: FakeClock
) -> None:
    async with sqlite_db.admin_session() as s:  # bootstrap/test path: guard intentionally off
        s.add_all(
            [
                m.Tenant(id=A, name="a", created_at=clock.now()),
                m.Tenant(id=B, name="b", created_at=clock.now()),
            ]
        )
    async with sqlite_db.admin_session() as s:
        assert len((await s.execute(select(m.Tenant))).scalars().all()) == 2


async def test_tenant_row_cross_tenant_write_and_delete_refused(
    sqlite_db: Database, clock: FakeClock
) -> None:
    async with sqlite_db.session(A) as s:
        s.add(m.Tenant(id=A, name="a", created_at=clock.now()))
    with pytest.raises(TenantContextError, match="cross-tenant write"):
        async with sqlite_db.session(A) as s:
            s.add(m.Tenant(id=B, name="b", created_at=clock.now()))
            await s.flush()
    async with sqlite_db.session(B) as s:
        s.add(m.Tenant(id=B, name="b", created_at=clock.now()))
        await s.flush()
        await seed_chain(s, B, 200)
    # a detached object owned by B, smuggled into A's session, must not be deletable
    with pytest.raises(TenantContextError, match="cross-tenant delete"):
        async with sqlite_db.session(A) as s:
            ghost = m.Strategy(
                id=u(201), tenant_id=B, name="s200", instrument="XAUUSD", timeframe="M15",
                created_at=b.T0,
            )  # fmt: skip
            make_transient_to_detached(ghost)
            s.add(ghost)
            await s.delete(ghost)
            await s.flush()
    async with sqlite_db.admin_session() as s:
        assert (await s.execute(select(m.Strategy.id))).scalar_one() == u(201)


async def test_in_memory_sqlite_database_works() -> None:
    db = Database("sqlite+aiosqlite:///:memory:")
    await db.ping()
    await db.dispose()


# ---- audit retry exhaustion -------------------------------------------------------------------
async def test_audit_append_gives_up_after_retries(
    sqlite_db: Database,
    clock: FakeClock,
    ids: SequentialIdGenerator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0

    async def always_conflict(*_a: object, **_k: object) -> None:
        nonlocal calls
        calls += 1
        raise IntegrityError("stmt", {}, Exception("unique(tenant_id, seq)"))

    monkeypatch.setattr(audit.AuditLog, "record", always_conflict)
    with pytest.raises(RuntimeError, match="after retries"):
        await audit.append(sqlite_db, A, clock, ids, actor="u", action="x", target="t", attempts=3)
    assert calls == 3


# ---- API edges --------------------------------------------------------------------------------
async def test_tenant_endpoint_uses_scoped_session(sqlite_db: Database) -> None:
    app = create_app(load_settings(), db=sqlite_db)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c,
    ):
        body = (await c.get("/api/v1/tenant")).json()
    assert body == {"id": str(default_tenant_id()), "name": "default"}


async def test_ready_without_redis_reports_only_database(sqlite_db: Database) -> None:
    app = create_app(load_settings(), db=sqlite_db, bootstrap=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        body = (await c.get("/ready")).json()
    assert body["checks"] == {"database": {"ok": True}}


async def test_app_owning_its_resources_closes_them_on_shutdown(tmp_path: Path) -> None:
    url = f"sqlite+aiosqlite:///{(tmp_path / 'own.sqlite3').as_posix()}"
    settings = load_settings(database_url=url, redis_url="redis://127.0.0.1:6399/0")
    app = create_app(settings, bootstrap=False)  # no injected db => app owns db and redis client
    assert app.state.redis is not None
    async with app.router.lifespan_context(app):
        pass  # startup + graceful shutdown (dispose db, aclose redis) must not raise
