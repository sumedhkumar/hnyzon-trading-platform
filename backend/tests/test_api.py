"""API shell: health/ready/metrics, error model, request ids, tenant dependency, SSE."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from app.api.deps import tenant_id_dep
from app.api.main import create_app
from app.api.security import POLICY, PUBLIC
from app.api.sse import format_sse, sse_response, with_heartbeat
from app.core.config import load_settings
from app.core.errors import ConfigError, TenantContextError, UnknownInstrumentError
from app.platform.bootstrap import default_tenant_id
from app.platform.db.session import Database


class _Redis:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok

    async def ping(self) -> bool:
        if not self.ok:
            raise ConnectionError("redis://user:pw@host down")
        return True


async def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


@pytest.fixture
async def app(sqlite_db: Database) -> AsyncIterator[FastAPI]:
    a = create_app(load_settings(), db=sqlite_db, redis=_Redis())
    async with a.router.lifespan_context(a):
        yield a


async def test_health_and_ready_ok(app: FastAPI) -> None:
    async with await _client(app) as c:
        assert (await c.get("/health")).json() == {"status": "ok"}
        r = await c.get("/ready")
        assert r.status_code == 200
        assert r.json()["checks"] == {"database": {"ok": True}, "redis": {"ok": True}}


async def test_ready_names_degraded_dependency_without_leaking_dsn(sqlite_db: Database) -> None:
    a = create_app(load_settings(), db=sqlite_db, redis=_Redis(ok=False), bootstrap=False)
    async with await _client(a) as c:
        r = await c.get("/ready")
    assert r.status_code == 503
    body = r.json()
    assert body["degraded"] == ["redis"] and body["checks"]["redis"]["reason"] == "ConnectionError"
    assert "user:pw" not in r.text


async def test_metrics_endpoint_counts_requests(app: FastAPI) -> None:
    async with await _client(app) as c:
        await c.get("/health")
        text = (await c.get("/metrics")).text
    assert 'hnyzon_http_requests_total{method="GET",route="/health",status="200"} 1.0' in text


async def test_request_id_header_roundtrip_and_generation(app: FastAPI) -> None:
    async with await _client(app) as c:
        assert (await c.get("/health", headers={"X-Request-ID": "abc123"})).headers[
            "x-request-id"
        ] == "abc123"
        generated = (await c.get("/health", headers={"X-Request-ID": "bad id!"})).headers[
            "x-request-id"
        ]
    assert generated != "bad id!" and len(generated) == 32


async def test_error_model_for_domain_validation_http_and_unhandled(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    for path in (
        "/boom/domain",
        "/boom/crash",
        "/boom/int/{n}",
    ):  # routes added by a test must be declared open
        monkeypatch.setitem(POLICY, ("GET", path), PUBLIC)

    @app.get("/boom/domain")
    async def _d() -> None:
        raise UnknownInstrumentError("no such thing", missing_input="instrument_master:X")

    @app.get("/boom/crash")
    async def _c() -> None:
        raise RuntimeError("secret internals sk-abcdefghijklmnopqrstuvwx")

    @app.get("/boom/int/{n}")
    async def _i(n: int) -> int:
        return n

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    ) as c:
        d = await c.get("/boom/domain", headers={"X-Request-ID": "cid1"})
        assert d.status_code == 422
        assert d.json()["error"] == {
            "code": "unknown_instrument", "message": "no such thing",
            "correlation_id": "cid1", "missing_input": "instrument_master:X",
        }  # fmt: skip
        v = await c.get("/boom/int/notanint")
        assert v.status_code == 422 and v.json()["error"]["code"] == "validation_error"
        n = await c.get("/nope")
        assert n.status_code == 404 and n.json()["error"]["code"] == "http_404"
        x = await c.get("/boom/crash")
        assert x.status_code == 500
        assert x.json()["error"]["code"] == "internal_error"
        assert "sk-abc" not in x.text and "Traceback" not in x.text


async def test_meta_exposes_environment_badge_inputs(app: FastAPI) -> None:
    async with await _client(app) as c:
        body = (await c.get("/api/v1/meta")).json()
    assert body["environment"] == "PAPER" and body["live_execution_enabled"] is False


async def test_default_tenant_bootstrapped_on_startup(app: FastAPI) -> None:
    from sqlalchemy import select

    from app.platform.db.models import Tenant

    async with app.state.db.session(default_tenant_id()) as s:
        assert (await s.execute(select(Tenant.name))).scalar_one() == "default"


async def test_multi_tenant_mode_fails_closed_without_auth(sqlite_db: Database) -> None:
    a = create_app(
        load_settings(single_tenant=False, auth_mode="local"), db=sqlite_db, bootstrap=False
    )
    async with await _client(a) as c:
        r = await c.get("/api/v1/meta")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthorized"
    assert r.json()["error"]["missing_input"] == "login"


def test_multi_tenant_mode_without_login_cannot_even_be_configured() -> None:
    with pytest.raises(ConfigError, match="AUTH_MODE=none is refused"):
        load_settings(single_tenant=False)
    with pytest.raises(ConfigError, match="AUTH_MODE=none is refused"):
        load_settings(environment="LIVE", live_execution_enabled=True)


def test_tenant_dependency_refuses_a_request_without_a_principal_when_login_is_required() -> None:
    class _Req:
        class app:
            class state:
                settings = load_settings(single_tenant=False, auth_mode="local")

        class state:
            principal = None

    with pytest.raises(TenantContextError):
        tenant_id_dep(_Req())  # type: ignore[arg-type]


def test_tenant_dependency_uses_configured_default_name() -> None:
    class _Req:
        class app:
            class state:
                settings = load_settings(default_tenant_name="acme")

        class state:
            principal = None

    assert tenant_id_dep(_Req()) == default_tenant_id("acme")  # type: ignore[arg-type]


def test_format_sse() -> None:
    assert format_sse({"a": 1}, event="progress", id="7") == (
        'id: 7\nevent: progress\ndata: {"a": 1}\n\n'
    )
    assert format_sse("l1\nl2") == "data: l1\ndata: l2\n\n"


async def test_sse_heartbeat_and_clean_close() -> None:
    closed = asyncio.Event()

    async def source() -> AsyncIterator[tuple[str | None, Any]]:
        try:
            yield "start", {"n": 1}
            await asyncio.sleep(0.12)
            yield None, "late"
        finally:
            closed.set()

    chunks = [c async for c in with_heartbeat(source(), heartbeat=0.04)]
    assert chunks[0].startswith("event: start")
    assert ": heartbeat\n\n" in chunks
    assert chunks[-1] == "data: late\n\n"
    assert closed.is_set()


async def test_sse_cancellation_closes_source() -> None:
    closed = asyncio.Event()

    async def forever() -> AsyncIterator[tuple[str | None, Any]]:
        try:
            while True:
                await asyncio.sleep(10)
                yield None, "x"
        finally:
            closed.set()

    gen = with_heartbeat(forever(), heartbeat=0.02)
    assert await gen.__anext__() == ": heartbeat\n\n"
    await gen.aclose()
    assert closed.is_set()


async def test_sse_response_headers(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(POLICY, ("GET", "/stream"), PUBLIC)

    async def src() -> AsyncIterator[tuple[str | None, Any]]:
        yield "done", {"ok": True}

    @app.get("/stream")
    async def _s() -> Any:
        return sse_response(src(), heartbeat=1)

    async with await _client(app) as c:
        r = await c.get("/stream")
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-cache"
    assert 'event: done\ndata: {"ok": true}' in r.text
