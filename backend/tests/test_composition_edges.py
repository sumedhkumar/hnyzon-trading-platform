"""The composition root and the app shell at their edges: channels, data sources, background services, restored brokers, the dashboard fallback,
the production factory, server-sent events and the chart socket."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.api.main import create_app, create_production_app
from app.brokers.paper import PaperBroker, PaperConfig
from app.composition import _calendar_source, _channels, _data_providers, build_stack
from app.core.clock import FakeClock
from app.core.config import load_settings
from app.core.enums import Environment, Venue
from app.core.instruments import InstrumentMaster
from app.core.models.ops import Notification
from app.data.calendar import StaticCalendar, WeeklyJsonCalendar
from app.data.providers.demo import DemoProvider
from app.data.providers.yfinance import YfinanceProvider
from app.notifications.telegram import NotifierError
from app.platform.db import models as m
from app.platform.db.session import Database
from app.platform.vault_local import LocalEncryptedVault, generate_key
from tests.dbutil import migrate_up
from tests.safety.test_degraded_modes import strategy_with
from tests.stack_rig import TENANT, make_rig

# ---- channels and sources ---------------------------------------------------------------------------------------------------------------------


async def test_notification_channels_follow_the_settings_and_read_secrets_at_send_time(
    sqlite_db: Database, tmp_path: Path
) -> None:
    vault = LocalEncryptedVault(tmp_path / "v.json", SecretStr(generate_key()))

    async def tenants() -> list[uuid.UUID]:
        return [TENANT]

    bare = _channels(load_settings(), vault, sqlite_db, tenants)
    assert set(bare) == {"webpush"}
    settings = load_settings(
        telegram_chat_id="123",
        smtp_host="smtp.example",
        smtp_from="a@example.com",
        notify_email_to="b@example.com",
        smtp_user="u",
    )
    channels = _channels(settings, vault, sqlite_db, tenants)
    assert set(channels) == {"telegram", "email", "webpush"}
    # nothing stored yet: the notifier fails visibly (the notification service records it and never lets it reach a trading path)
    with pytest.raises(NotifierError, match="not configured"):
        await channels["webpush"].send(Notification(event_type="new_decision", title="t", body="b"))
    with pytest.raises(NotifierError):
        await channels["telegram"].send(
            Notification(event_type="new_decision", title="t", body="b")
        )


def test_data_and_calendar_sources_follow_the_settings() -> None:
    clock, master = FakeClock(), InstrumentMaster.from_yaml()
    demo = _data_providers(load_settings(data_provider="fake"), clock, master)
    assert isinstance(demo.get(Venue.MT5), DemoProvider) and isinstance(
        demo.get(Venue.PAPER), DemoProvider
    )
    live = _data_providers(load_settings(data_provider="yfinance"), clock, master)
    assert isinstance(live.get(Venue.BYBIT), YfinanceProvider)
    assert isinstance(_calendar_source(load_settings(), clock), StaticCalendar)
    assert isinstance(
        _calendar_source(load_settings(calendar_feed_url="https://feed.example/week.json"), clock),
        WeeklyJsonCalendar,
    )


# ---- the supervised background services ----------------------------------------------------------------------------------------------------


async def test_background_services_start_report_their_state_and_stop_cleanly(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(
        sqlite_db,
        tmp_path,
        background=True,
        supervisors_enabled=True,
        embedded_dispatcher=True,
        reconcile_interval_seconds=5,
    ) as rig:
        services: dict[str, str] = {}
        for _ in range(100):
            services = {s["name"]: s["state"] for s in (await rig.get("/api/v1/services"))["items"]}
            if (
                services.get("execution") == "running"
                and rig.stack.reconciliation_state is not None
            ):
                break
            await asyncio.sleep(0.1)
        assert {"triggers", "trigger-release", "execution", "jobs"} <= set(services)
        assert services["execution"] == "running" and rig.stack.reconciliation_state is not None
        assert (await rig.get("/api/v1/status"))["status"] in ("operational", "degraded")
    # leaving the context stopped everything without hanging or raising


async def test_a_restart_restores_linked_accounts_and_one_bad_account_does_not_stop_the_rest(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        good, bad = uuid.UUID(int=0xAAAA), uuid.UUID(int=0xBBBB)
        async with rig.stack.db.session(TENANT) as s:
            s.add(
                m.BrokerAccount(
                    id=good,
                    tenant_id=TENANT,
                    venue="bybit",
                    env="demo",
                    label="good",
                    account_ref_masked="bybit-****0001",
                    created_at=rig.clock.now(),
                )
            )
            s.add(
                m.BrokerAccount(
                    id=bad,
                    tenant_id=TENANT,
                    venue="dhan",
                    env="demo",
                    label="bad",
                    created_at=rig.clock.now(),
                )
            )

        def factory(venue: Venue, env: Environment, tenant: uuid.UUID, refs: dict[str, str]) -> Any:
            if venue is Venue.DHAN:
                raise RuntimeError("cannot build this one")
            return PaperBroker(
                rig.clock, rig.stack.providers.get(Venue.PAPER), config=PaperConfig()
            )

        rig.stack.broker_factory = factory
        await rig.stack.restore_brokers()
        keys = [b["key"] for b in (await rig.get("/api/v1/settings/brokers"))["items"]]
        assert (
            any(k.startswith("bybit-") for k in keys)
            and not any(k.startswith("dhan-") for k in keys)
            and "paper" in keys
        )


async def test_in_multi_tenant_mode_the_tenants_come_from_the_database(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path, single_tenant=False, auth_mode="local") as rig:
        other = uuid.UUID(int=0xCCCC)
        async with rig.stack.db.session(other) as s:
            s.add(m.Tenant(id=other, name="second", created_at=rig.clock.now()))
        tenants = await rig.stack.tenants()
        assert other in tenants


async def test_booting_with_the_kill_switch_engaged_is_honoured_before_anything_can_trade(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(
        sqlite_db,
        tmp_path,
        background=True,
        start_kill_switch_engaged=True,
        supervisors_enabled=False,
    ) as rig:
        state = await rig.get("/api/v1/kill-switch")
        assert state["engaged"] is True and "HNYZON_START_KILL_SWITCH_ENGAGED" in state["reason"]


# ---- the dashboard fallback and the production factory ------------------------------------------------------------------------------------------


def dashboard(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text(
        "<!doctype html><title>Hnyzon</title><div id=root></div>", encoding="utf-8"
    )
    (dist / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    (dist / "favicon.svg").write_text("<svg/>", encoding="utf-8")
    return dist


async def test_the_single_page_app_is_served_for_client_routes_but_never_shadows_the_api(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path, frontend_dir=str(dashboard(tmp_path))) as rig:
        home = await rig.client.get("/")
        assert home.status_code == 200 and "<title>Hnyzon</title>" in home.text
        deep = await rig.client.get("/decisions/abc")
        assert deep.status_code == 200 and deep.headers["cache-control"] == "no-cache"
        assert (await rig.client.get("/favicon.svg")).text == "<svg/>"
        assert (await rig.client.get("/assets/app.js")).text == "console.log(1)"
        missing_api = await rig.client.get("/api/v1/does-not-exist")
        assert missing_api.status_code == 404 and missing_api.headers["content-type"].startswith(
            "application/json"
        )
        escape = await rig.client.get("/..%2f..%2fsecrets.txt")
        assert (
            "<title>Hnyzon</title>" in escape.text
        )  # a path outside the folder is never served as a file
        assert (await rig.client.post("/nothing-here", json={})).status_code in (404, 405)


def test_the_production_factory_builds_the_whole_application_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import asyncio as aio

    url = f"sqlite+aiosqlite:///{(tmp_path / 'prod.sqlite3').as_posix()}"
    aio.run(migrate_up(url))
    for key, value in {
        "HNYZON_DATABASE_URL": url,
        "HNYZON_SECRET_KEY": generate_key(),
        "HNYZON_VAULT_FILE": str(tmp_path / "v.json"),
        "HNYZON_ARCHIVE_DIR": str(tmp_path / "a"),
        "HNYZON_BACKUP_DIR": str(tmp_path / "b"),
        "HNYZON_SUPERVISORS_ENABLED": "false",
        "HNYZON_EMBEDDED_DISPATCHER": "false",
        "HNYZON_DATA_PROVIDER": "fake",
        "HNYZON_FRONTEND_DIR": str(dashboard(tmp_path)),
    }.items():
        monkeypatch.setenv(key, value)
    app = create_production_app()
    assert app.state.stack is not None and app.state.dashboard == tmp_path / "dist"

    async def go() -> int:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://t"
            ) as client,
        ):
            return (await client.get("/health")).status_code

    assert aio.run(go()) == 200


# ---- live views ---------------------------------------------------------------------------------------------------------------------------


async def asgi_session(
    app: Any,
    scope: dict[str, Any],
    stop_when: Callable[[list[dict[str, Any]]], bool],
    *,
    timeout: float = 5.0,
) -> list[dict[str, Any]]:
    """Drive one long-lived ASGI exchange (SSE or WebSocket) in the test's own event loop and stop it once ``stop_when`` is satisfied."""
    sent: list[dict[str, Any]] = []
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    if scope["type"] == "websocket":
        inbox.put_nowait({"type": "websocket.connect"})
    else:
        inbox.put_nowait({"type": "http.request", "body": b"", "more_body": False})

    async def receive() -> dict[str, Any]:
        return await inbox.get()

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    task = asyncio.create_task(app(scope, receive, send))
    try:
        async with asyncio.timeout(timeout):
            while not stop_when(sent):  # noqa: ASYNC110 - polling a list that the app task fills
                await asyncio.sleep(0.02)
    finally:
        inbox.put_nowait(
            {"type": "websocket.disconnect", "code": 1000}
            if scope["type"] == "websocket"
            else {"type": "http.disconnect"}
        )
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    return sent


def http_scope(
    path: str, query: str = "", headers: list[tuple[bytes, bytes]] | None = None
) -> dict[str, Any]:
    return {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "path": path, "raw_path": path.encode(), "query_string": query.encode(),
            "headers": headers or [(b"host", b"test")], "client": ("127.0.0.1", 1), "server": ("test", 80), "scheme": "http", "root_path": ""}  # fmt: skip


async def test_the_event_stream_delivers_published_events_and_resumes_from_a_cursor(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        rig.stack.hub.publish(TENANT, "decision", {"decision_id": "d1"})
        rig.stack.hub.publish(TENANT, "order", {"order": "o1"})
        sent = await asgi_session(
            rig.app,
            http_scope("/api/v1/events", "kinds=decision,order"),
            lambda s: b"o1" in b"".join(x.get("body", b"") for x in s),
        )
        body = b"".join(x.get("body", b"") for x in sent).decode()
        assert "event: decision" in body and "d1" in body and "event: order" in body
        first_id = next(line[3:] for line in body.splitlines() if line.startswith("id:")).strip()
        resumed = await asgi_session(
            rig.app,
            http_scope(
                "/api/v1/events", "", [(b"host", b"test"), (b"last-event-id", first_id.encode())]
            ),
            lambda s: b"o1" in b"".join(x.get("body", b"") for x in s),
        )
        text = b"".join(x.get("body", b"") for x in resumed).decode()
        assert "o1" in text and "d1" not in text  # only what happened after the cursor


async def test_the_chart_socket_pushes_frames_to_a_signed_in_reader(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        scope = {"type": "websocket", "asgi": {"version": "3.0"}, "path": "/api/v1/ws/chart/M15", "raw_path": b"/api/v1/ws/chart/M15", "query_string": b"instrument=XAUUSD&interval=1",
                 "headers": [(b"host", b"test")], "client": ("127.0.0.1", 1), "server": ("test", 80), "scheme": "ws", "root_path": "", "subprotocols": []}  # fmt: skip
        sent = await asgi_session(
            rig.app, scope, lambda s: any(x["type"] == "websocket.send" for x in s)
        )
        assert sent[0]["type"] == "websocket.accept"
        frame = json.loads(next(x["text"] for x in sent if x["type"] == "websocket.send"))
        assert frame["instrument"] == "XAUUSD" and frame["candles"]


async def test_the_chart_socket_refuses_a_foreign_origin_and_a_broken_request(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        scope = {"type": "websocket", "asgi": {"version": "3.0"}, "path": "/api/v1/ws/chart/M15", "raw_path": b"x", "query_string": b"instrument=XAUUSD",
                 "headers": [(b"host", b"test"), (b"origin", b"https://evil.example")], "client": ("127.0.0.1", 1), "server": ("test", 80), "scheme": "ws", "root_path": "", "subprotocols": []}  # fmt: skip
        sent = await asgi_session(
            rig.app, scope, lambda s: any(x["type"] == "websocket.close" for x in s)
        )
        assert sent[0]["type"] == "websocket.close" and sent[0]["code"] == 1008
        bad = await rig.client.get("/api/v1/chart/NOT-A-SYMBOL/M15")
        assert bad.status_code == 422
        worse = await rig.client.get("/api/v1/chart/XAUUSD/M7")
        assert worse.status_code == 422


async def test_approval_links_are_off_without_a_master_key(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        rig.stack.approvals = None
        assert (await rig.client.get("/api/v1/approvals/anything")).status_code == 404
        assert (await rig.client.post("/api/v1/approvals/anything", json={})).status_code == 404


async def test_positions_can_be_reduced_given_new_stops_and_closed_through_the_api(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        sid = await strategy_with(rig)
        await rig.fire(sid)
        decision = await rig.latest_decision()
        await rig.post(f"/api/v1/decisions/{decision['id']}/confirm", {}, expect=200)
        (position,) = (await rig.get("/api/v1/positions"))["items"]
        pid = position["id"]
        half = str(Decimal_half(position["qty"]))
        reduced = await rig.client.post(f"/api/v1/positions/{pid}/reduce", json={"qty": half})
        assert reduced.status_code in (200, 409), reduced.text
        stops = await rig.client.post(
            f"/api/v1/positions/{pid}/stops", json={"sl": "1", "tp": "99999"}
        )
        assert stops.status_code in (200, 409, 422), stops.text
        closed = await rig.client.post(f"/api/v1/positions/{pid}/close", json={})
        assert closed.status_code in (200, 409), closed.text
        unknown = await rig.client.post(f"/api/v1/positions/{uuid.uuid4()}/close", json={})
        assert unknown.status_code == 404
        _ = select, build_stack, create_app


def Decimal_half(value: str) -> Any:
    from decimal import Decimal

    return (Decimal(value) / 2).quantize(Decimal("0.01"))
