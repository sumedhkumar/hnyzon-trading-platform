"""FR-M2-02/09 through the real HTTP stack (ASGI): auth, flood, ack latency, inbox, SSE, isolation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import statistics
import time
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from pydantic import SecretStr

from app.api.main import create_app
from app.core.clock import FakeClock
from app.core.config import load_settings
from app.platform.db import models as m
from app.platform.db.session import Database
from app.platform.vault_local import LocalEncryptedVault, generate_key
from app.triggers.auth import HEADER_SIGNATURE, HEADER_TIMESTAMP, HEADER_TOKEN, sign
from app.triggers.runtime import build_runtime
from tests.dbutil import u

NOW = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)  # Monday: forex open
A, B = u(9001), u(9002)


class Env:
    def __init__(
        self, app: FastAPI, client: httpx.AsyncClient, clock: FakeClock, db: Database
    ) -> None:
        self.app, self.client, self.clock, self.db = app, client, clock, db
        self.rt = app.state.triggers

    async def credential(self, mode: str = "token", label: str = "tv") -> dict:
        r = await self.client.post(
            "/api/v1/webhook-credentials", json={"label": label, "mode": mode}
        )
        assert r.status_code == 201, r.text
        return r.json()

    def alert(self, **kw: object) -> dict:
        base = {"strategy": "gold", "ticker": "OANDA:XAUUSD", "interval": "15", "action": "buy",
                "time": "2026-01-05T11:45:00Z"}  # fmt: skip
        return {**base, **kw}

    async def post(self, cred: dict, payload: dict | bytes, **headers: str) -> httpx.Response:
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        h = dict(headers)
        if cred["mode"] == "token":
            h.setdefault(HEADER_TOKEN, cred["secret"])
        else:
            ts = int(self.clock.now().timestamp())
            h.setdefault(HEADER_TIMESTAMP, str(ts))
            h.setdefault(HEADER_SIGNATURE, sign(cred["secret"], ts, body))
        return await self.client.post(
            f"/api/v1/webhooks/{cred['credential_id']}", content=body, headers=h
        )

    async def strategy(self, name: str = "gold", **kw: object) -> None:
        async with self.db.session(A) as s:
            s.add(m.Strategy(id=uuid.uuid4(), tenant_id=A, name=name, instrument=str(kw.get("instrument", "XAUUSD")),
                             timeframe=str(kw.get("timeframe", "M15")), state=str(kw.get("state", "paper")),
                             trigger_mode=str(kw.get("mode", "ai_filter")), config=dict(kw.get("config", {})),  # type: ignore[call-overload]
                             created_at=self.clock.now()))  # fmt: skip


@pytest.fixture
async def env(
    sqlite_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Env]:
    clock = FakeClock(NOW)
    settings = load_settings(single_tenant=True, default_tenant_name="acme")
    vault = LocalEncryptedVault(tmp_path / "v.json", SecretStr(generate_key()))
    from app.api.metrics import Metrics

    probe = Metrics()
    rt = build_runtime(settings, sqlite_db, probe.registry, clock=clock, vault=vault)
    app = create_app(settings, db=sqlite_db, runtime=rt, bootstrap=False)
    app.state.metrics = probe
    async with sqlite_db.session(A) as s:
        s.add(m.Tenant(id=A, name="acme", created_at=NOW))
    # the single-tenant dependency must resolve to tenant A for this test only
    import app.api.deps as deps

    monkeypatch.setattr(deps, "default_tenant_id", lambda name="default": A)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("203.0.113.9", 5000)),
            base_url="http://t",
        ) as client,
    ):
        e = Env(app, client, clock, sqlite_db)
        await e.strategy()
        yield e


# ---- authentication / acceptance --------------------------------------------------------------
async def test_signed_webhook_creates_one_queued_trigger_and_acks_with_202(env: Env) -> None:
    cred = await env.credential()
    r = await env.post(cred, env.alert())
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["outcome"] == "accepted" and body["status"] == "received" and body["trigger_id"]
    detail = (await env.client.get(f"/api/v1/triggers/{body['trigger_id']}")).json()
    assert (
        detail["source"] == "webhook"
        and detail["instrument"] == "XAUUSD"
        and detail["direction"] == "buy"
    )
    assert [h["to"] for h in detail["history"]] == ["received"]
    assert "token" not in json.dumps(detail["raw"])


async def test_hmac_credential_end_to_end_and_replay_is_refused(env: Env) -> None:
    cred = await env.credential("hmac", "ea")
    payload = json.dumps(env.alert()).encode()
    ts = int(env.clock.now().timestamp())
    headers = {HEADER_TIMESTAMP: str(ts), HEADER_SIGNATURE: sign(cred["secret"], ts, payload)}
    assert (await env.post(cred, payload, **headers)).status_code == 202
    replay = await env.post(cred, payload, **headers)
    assert replay.status_code == 401 and replay.json()["error"]["code"] == "unauthorized"


async def test_bad_credentials_all_look_identical_and_are_counted(env: Env) -> None:
    cred = await env.credential()
    wrong = await env.post(cred, env.alert(), **{HEADER_TOKEN: "nope"})
    unknown = await env.client.post(
        "/api/v1/webhooks/whk_" + "0" * 32 + "_" + "x" * 20, json=env.alert()
    )
    garbage = await env.client.post("/api/v1/webhooks/not-a-credential", json=env.alert())
    for r in (wrong, unknown, garbage):
        assert r.status_code == 401
        assert r.json()["error"]["message"] == "authentication failed" and set(r.json()["error"]) == {
            "code", "message", "correlation_id"}  # fmt: skip
    metrics = (await env.client.get("/metrics")).text
    assert 'hnyzon_webhook_auth_failures_total{reason="bad_token"} 1.0' in metrics
    assert 'reason="unknown_credential"' in metrics and 'reason="malformed_credential"' in metrics


async def test_oversize_body_gets_413_with_the_limit(env: Env) -> None:
    cred = await env.credential()
    r = await env.post(cred, b"x" * 70_000)
    assert r.status_code == 413 and r.json()["error"]["limit"] == 65536


async def test_token_in_query_string_and_body_are_accepted_for_tradingview(env: Env) -> None:
    cred = await env.credential()
    url = f"/api/v1/webhooks/{cred['credential_id']}"
    q = await env.client.post(
        f"{url}?token={cred['secret']}", json=env.alert(time="2026-01-05T11:30:00Z")
    )
    b = await env.client.post(
        url, json={**env.alert(time="2026-01-05T11:15:00Z"), "passphrase": cred["secret"]}
    )
    assert (q.status_code, b.status_code) == (202, 202)
    listing = (await env.client.get("/api/v1/triggers")).json()["items"]
    assert len(listing) == 2 and all("passphrase" not in json.dumps(i) for i in listing)


# ---- outcomes ---------------------------------------------------------------------------------
async def test_duplicate_exit_and_rejected_payloads(env: Env) -> None:
    cred = await env.credential()
    first = (await env.post(cred, env.alert())).json()
    dup = await env.post(cred, env.alert())
    assert dup.status_code == 200 and dup.json()["outcome"] == "deduplicated"
    assert dup.json()["trigger_id"] == first["trigger_id"] and dup.json()["duplicate_count"] == 1
    exit_ = await env.post(cred, env.alert(action="close"))
    assert exit_.status_code == 200 and exit_.json() == {
        "outcome": "ignored", "trigger_id": None, "status": None, "reason": "unsupported_action:close"}  # fmt: skip
    for payload, reason in (
        (env.alert(ticker="DOGEUSD"), "unknown_instrument"),
        (env.alert(strategy="nope"), "unknown_strategy"),
        (env.alert(interval="60"), "timeframe_mismatch"),
        (b"{not json", "invalid_json"),
    ):
        r = await env.post(cred, payload)
        assert r.status_code == 422 and r.json()["error"]["reason"] == reason, r.text


async def test_market_closed_and_draft_strategy_are_blocked_visibly(env: Env) -> None:
    cred = await env.credential()
    await env.strategy("idea", state="draft")
    r = await env.post(cred, env.alert(strategy="idea", time="2026-01-05T11:30:00Z"))
    assert (
        r.status_code == 200
        and r.json()["outcome"] == "blocked"
        and r.json()["reason"] == "strategy_state:draft"
    )
    env.clock.set(datetime(2026, 1, 10, 12, 0, tzinfo=UTC))  # Saturday
    closed = await env.post(cred, env.alert(time="2026-01-09T20:00:00Z"))
    assert (
        closed.json()["outcome"] == "blocked" and closed.json()["reason"] == "market_closed:weekend"
    )


# ---- flood / latency (PRD M2 acceptance) ------------------------------------------------------
async def test_flood_of_100_webhooks_is_rate_limited_and_the_response_says_why(env: Env) -> None:
    env.app.state.settings = env.app.state.settings.model_copy(
        update={"webhook_rate_limit_per_minute": 30}
    )
    cred = await env.credential()
    responses = []
    from datetime import timedelta

    for i in range(100):  # 100 distinct M15 bars, so only the rate limiter can stop them
        bar = datetime(2026, 1, 5, 11, 45, tzinfo=UTC) - timedelta(minutes=15 * i)
        responses.append(await env.post(cred, env.alert(time=bar.isoformat())))
    codes = [r.status_code for r in responses]
    assert codes.count(202) == 30 and codes.count(429) == 70 and set(codes) == {202, 429}
    limited = next(r for r in responses if r.status_code == 429)
    err = limited.json()["error"]
    assert err["code"] == "rate_limited" and err["scope"] == "tenant" and err["limit"] == 30
    assert "30 per 60s exceeded" in err["message"] and 1 <= err["retry_after"] <= 60
    assert limited.headers["Retry-After"] == str(err["retry_after"])
    assert (
        'hnyzon_webhook_rate_limited_total{scope="tenant"}'
        in (await env.client.get("/metrics")).text
    )
    env.clock.advance(seconds=130)  # the window passes: service resumes, nothing was lost silently
    assert (await env.post(cred, env.alert(time="2026-01-05T11:45:00Z"))).status_code in (200, 202)


async def test_per_ip_limit_protects_authentication_itself(env: Env) -> None:
    env.app.state.settings = env.app.state.settings.model_copy(
        update={"webhook_ip_rate_limit_per_minute": 5}
    )
    outcomes = [
        (
            await env.client.post("/api/v1/webhooks/whk_" + "0" * 32 + "_" + "y" * 20, json={})
        ).status_code
        for _ in range(8)
    ]
    assert outcomes == [401] * 5 + [429] * 3


async def test_webhook_ack_p95_is_under_500ms(env: Env) -> None:
    cred = await env.credential()
    latencies = []
    for i in range(50):
        started = time.perf_counter()
        r = await env.post(cred, env.alert(time=f"2026-01-05T{i // 4:02d}:{(i % 4) * 15:02d}:00Z"))
        latencies.append(time.perf_counter() - started)
        assert r.status_code in (200, 202)
    p95 = statistics.quantiles(latencies, n=20)[18]
    assert p95 < 0.5, f"p95 ack {p95 * 1000:.0f} ms"


# ---- manual trigger / inbox / detail ----------------------------------------------------------
async def test_manual_trigger_and_inbox_filters_and_paging(env: Env) -> None:
    ids = []
    for _ in range(5):
        env.clock.advance(seconds=1)
        r = await env.client.post(
            "/api/v1/triggers",
            json={"strategy": "gold", "instrument": "gold", "timeframe": "M15", "direction": "buy"},
        )
        assert r.status_code == 202 and r.json()["outcome"] == "accepted"
        ids.append(r.json()["trigger_id"])
    page1 = (await env.client.get("/api/v1/triggers?limit=2")).json()
    assert [i["id"] for i in page1["items"]] == ids[::-1][:2] and page1["next_cursor"]
    page2 = (await env.client.get(f"/api/v1/triggers?limit=2&cursor={page1['next_cursor']}")).json()
    assert [i["id"] for i in page2["items"]] == ids[::-1][2:4]
    page3 = (await env.client.get(f"/api/v1/triggers?limit=2&cursor={page2['next_cursor']}")).json()
    assert [i["id"] for i in page3["items"]] == ids[::-1][4:] and page3["next_cursor"] is None
    assert (await env.client.get("/api/v1/triggers?status=judged")).json()["items"] == []
    assert (
        len(
            (
                await env.client.get("/api/v1/triggers?instrument=OANDA:XAUUSD&status=received")
            ).json()["items"]
        )
        == 5
    )
    assert (
        len((await env.client.get("/api/v1/triggers?since=2026-01-05T12:00:03Z")).json()["items"])
        == 3
    )
    assert (await env.client.get("/api/v1/triggers?cursor=junk")).status_code == 422
    assert (await env.client.get(f"/api/v1/triggers/{uuid.uuid4()}")).status_code == 404
    bad = await env.client.post(
        "/api/v1/triggers",
        json={"strategy": "gold", "instrument": "gold", "timeframe": "M15", "direction": "up"},
    )
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "validation_error"


# ---- credential management --------------------------------------------------------------------
async def test_credential_lifecycle_over_http(env: Env) -> None:
    cred = await env.credential(label="tradingview")
    assert cred["secret"] and cred["warning"].startswith("the secret is shown once")
    listed = (await env.client.get("/api/v1/webhook-credentials")).json()["items"]
    assert len(listed) == 1 and "secret" not in listed[0] and listed[0]["label"] == "tradingview"
    assert (await env.post(cred, env.alert())).status_code == 202
    rotated = (
        await env.client.post(f"/api/v1/webhook-credentials/{cred['credential_id']}/rotate")
    ).json()
    assert rotated["secret"] != cred["secret"]
    assert (
        await env.post(cred, env.alert(time="2026-01-05T11:30:00Z"))
    ).status_code == 401  # old secret dead
    assert (
        await env.post(
            {**cred, "secret": rotated["secret"]}, env.alert(time="2026-01-05T11:30:00Z")
        )
    ).status_code == 202
    assert (
        await env.client.delete(f"/api/v1/webhook-credentials/{cred['credential_id']}")
    ).status_code == 204
    assert (
        await env.post(
            {**cred, "secret": rotated["secret"]}, env.alert(time="2026-01-05T11:15:00Z")
        )
    ).status_code == 401
    other_tenant = "whk_" + B.hex + "_" + "z" * 20
    assert (
        await env.client.delete(f"/api/v1/webhook-credentials/{other_tenant}")
    ).status_code == 404
    assert (
        await env.client.post(f"/api/v1/webhook-credentials/{other_tenant}/rotate")
    ).status_code == 404
    assert (await env.client.delete("/api/v1/webhook-credentials/garbage")).status_code == 404


async def test_missing_vault_key_fails_closed_with_503(sqlite_db: Database) -> None:
    settings = load_settings(single_tenant=True)  # no HNYZON_SECRET_KEY
    app = create_app(settings, db=sqlite_db, bootstrap=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/api/v1/webhook-credentials", json={"label": "x"})
    assert (
        r.status_code == 401 or r.status_code == 503
    )  # 401 until a tenant exists; never a silent success
    assert r.json()["error"]["code"] in {"tenant_context_missing", "vault_not_configured"}


# ---- SSE ---------------------------------------------------------------------------------------
@contextlib.asynccontextmanager
async def serve(app: FastAPI) -> AsyncIterator[str]:
    """Real TCP server on an ephemeral port: httpx's ASGITransport buffers whole responses and so
    cannot exercise an endless SSE stream."""
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="off")
    )
    task = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110 - uvicorn exposes a flag, not an awaitable
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, timeout=5)


async def _read_events(
    client: httpx.AsyncClient, n: int, headers: dict[str, str] | None = None, timeout: float = 5.0
) -> list[dict]:
    events: list[dict] = []
    async with client.stream("GET", "/api/v1/triggers/stream", headers=headers or {}) as resp:
        assert resp.status_code == 200 and resp.headers["content-type"].startswith(
            "text/event-stream"
        )
        current: dict[str, str] = {}

        async def consume() -> None:
            async for line in resp.aiter_lines():
                if line.startswith(":"):
                    continue
                if line == "":
                    if current:
                        events.append(dict(current))
                        current.clear()
                    if len(events) >= n:
                        return
                    continue
                key, _, value = line.partition(": ")
                current[key] = value

        await asyncio.wait_for(consume(), timeout=timeout)
    return events


async def test_sse_streams_live_status_changes_and_resumes_from_last_event_id(env: Env) -> None:
    cred = await env.credential()
    first = (await env.post(cred, env.alert(time="2026-01-05T11:00:00Z"))).json()["trigger_id"]
    async with serve(env.app) as base, httpx.AsyncClient(base_url=base, timeout=10) as live_client:
        await _sse_checks(env, cred, first, live_client)


async def _sse_checks(env: Env, cred: dict, first: str, live_client: httpx.AsyncClient) -> None:
    reader = asyncio.create_task(_read_events(live_client, 1))
    await asyncio.sleep(0.3)
    second = (await env.post(cred, env.alert(time="2026-01-05T11:15:00Z"))).json()["trigger_id"]
    (live,) = await reader
    data = json.loads(live["data"])
    assert live["event"] == "status" and data["trigger_id"] == second and data["to"] == "received"
    assert live["id"] and "-" in live["id"]
    # reconnect with Last-Event-ID of the FIRST trigger's received event => replays the second one
    async with env.db.session(A) as s:
        from sqlalchemy import select

        first_hist = (
            await s.execute(
                select(m.TriggerStatusHistory).where(
                    m.TriggerStatusHistory.trigger_id == uuid.UUID(first)
                )
            )
        ).scalar_one()
    from app.triggers.bus import StatusEvent

    cursor = StatusEvent(A, first_hist.trigger_id, first_hist.id, 1, None, "received", None, first_hist.ts,
                         "XAUUSD", uuid.uuid4()).cursor  # fmt: skip
    replay = await _read_events(live_client, 1, {"Last-Event-ID": cursor})
    assert json.loads(replay[0]["data"])["trigger_id"] == second


async def test_tenant_isolation_over_the_api(env: Env) -> None:
    cred = await env.credential()
    await env.post(cred, env.alert())
    async with env.db.session(B) as s:
        s.add(m.Tenant(id=B, name="beta", created_at=NOW))
        await s.flush()  # no ORM relationship links them, so order the FK dependency explicitly
        s.add(m.Strategy(id=uuid.uuid4(), tenant_id=B, name="gold", instrument="XAUUSD", timeframe="M15",
                         state="paper", trigger_mode="ai_filter", config={}, created_at=NOW))  # fmt: skip
    from app.triggers.credentials import create_credential

    b_cred = await create_credential(env.db, env.rt.vault, env.clock, env.rt.ids, B, label="b")
    b_post = await env.client.post(
        f"/api/v1/webhooks/{b_cred.credential_id}",
        json=env.alert(time="2026-01-05T11:30:00Z"),
        headers={HEADER_TOKEN: b_cred.secret},
    )
    assert b_post.status_code == 202
    a_items = (await env.client.get("/api/v1/triggers")).json()["items"]
    assert (
        len(a_items) == 1 and a_items[0]["id"] != b_post.json()["trigger_id"]
    )  # A never sees B's trigger
    assert (
        await env.client.get(f"/api/v1/triggers/{b_post.json()['trigger_id']}")
    ).status_code == 404
    # A's secret cannot be used against B's credential id
    cross = await env.client.post(f"/api/v1/webhooks/{b_cred.credential_id}", json=env.alert(),
                                  headers={HEADER_TOKEN: cred["secret"]})  # fmt: skip
    assert cross.status_code == 401


async def test_whole_path_runs_offline_with_sockets_disabled(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DoD: with only fakes, the module runs offline (no network access is attempted)."""
    import socket

    def no_network(*a: object, **k: object) -> None:
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    cred = await env.credential()
    r = await env.post(cred, env.alert())
    assert r.status_code == 202
    await env.rt.dispatcher.handle(
        __import__("app.triggers.queue", fromlist=["TriggerJob"]).TriggerJob(
            A, uuid.UUID(r.json()["trigger_id"])
        )
    )
    assert (await env.client.get(f"/api/v1/triggers/{r.json()['trigger_id']}")).json()[
        "status"
    ] == "judged"
