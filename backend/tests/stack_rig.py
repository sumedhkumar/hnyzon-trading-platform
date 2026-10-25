"""The whole application over ASGI, offline: real composition root, real database, fake LLM and synthetic data, no network."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from pydantic import SecretStr

from app.api.main import create_app
from app.composition import Stack, build_stack
from app.core.clock import FakeClock, SequentialIdGenerator
from app.core.config import load_settings
from app.llm.fake import FakeLLM
from app.pipeline.archive import InMemoryArchive
from app.platform.bootstrap import default_tenant_id
from app.platform.db.session import Database
from app.platform.vault_factory import build_vault
from app.platform.vault_local import generate_key
from app.triggers.queue import TriggerJob
from tests.pipe_rig import ANALYST_OK, NOW, judge_json, script

TENANT_NAME = "acme"
TENANT = default_tenant_id(TENANT_NAME)


class Rig:
    def __init__(
        self, stack: Stack, app: FastAPI, client: httpx.AsyncClient, clock: FakeClock, llm: FakeLLM
    ) -> None:
        self.stack, self.app, self.client, self.clock, self.llm = stack, app, client, clock, llm

    async def get(self, path: str, **params: Any) -> Any:
        r = await self.client.get(path, params=params or None)
        assert r.status_code < 400, f"GET {path} -> {r.status_code}: {r.text}"
        return r.json()

    async def post(
        self, path: str, body: dict[str, Any] | None = None, *, expect: int | None = None
    ) -> Any:
        r = await self.client.post(path, json=body if body is not None else {})
        if expect is not None:
            assert r.status_code == expect, f"POST {path} -> {r.status_code}: {r.text}"
        else:
            assert r.status_code < 400, f"POST {path} -> {r.status_code}: {r.text}"
        return (
            r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text
        )

    async def put(self, path: str, body: dict[str, Any], *, expect: int | None = None) -> Any:
        r = await self.client.put(path, json=body)
        if expect is not None:
            assert r.status_code == expect, f"PUT {path} -> {r.status_code}: {r.text}"
        return r.json()

    async def setup_strategy(
        self, *, state: str = "paper", mode: str | None = None, bind_library: bool = True
    ) -> str:
        """Allow XAUUSD in the risk limits, create a strategy bound to a skill and move it to ``state``."""
        await self.put(
            "/api/v1/settings/limits",
            {"changes": {"allowed_instruments": ["XAUUSD"], "allowed_sessions": []}},
            expect=200,
        )
        created = await self.post(
            "/api/v1/strategies",
            {
                "name": "gold-intraday",
                "instrument": "XAUUSD",
                "timeframe": "M15",
                **({"trigger_mode": mode} if mode else {}),
            },
            expect=201,
        )
        sid = created["id"]
        if bind_library:
            await self.post("/api/v1/skills/seed-library", {}, expect=200)
            await self.post(
                f"/api/v1/strategies/{sid}/skills", {"slug": "smc-intraday"}, expect=200
            )
        if state != "draft":
            await self.post(f"/api/v1/strategies/{sid}/state", {"to": "paper"}, expect=200)
        return str(sid)

    async def fire(self, strategy_id: str, direction: str | None = "buy") -> dict[str, Any]:
        """Send a manual trigger and run the dispatcher job for it (the background loop is not running in tests)."""
        body = {
            "strategy": strategy_id,
            "instrument": "XAUUSD",
            "timeframe": "M15",
            "direction": direction,
        }
        r = await self.client.post("/api/v1/triggers", json=body)
        assert r.status_code in (200, 202), r.text
        data = r.json()
        if data.get("trigger_id"):
            await self.stack.runtime.dispatcher.handle(
                TriggerJob(TENANT, uuid.UUID(data["trigger_id"]))
            )
        return dict(data)

    async def latest_decision(self) -> dict[str, Any]:
        items = (await self.get("/api/v1/decisions"))["items"]
        assert items, "no decisions were recorded"
        return dict(await self.get(f"/api/v1/decisions/{items[0]['id']}"))


@asynccontextmanager
async def make_rig(
    db: Database,
    tmp_path: Path,
    *,
    llm: FakeLLM | None = None,
    background: bool = False,
    **settings: Any,
) -> AsyncIterator[Rig]:
    clock = FakeClock(NOW)
    fake = llm or FakeLLM(script(), model_fast="claude-sonnet-5-5", model_deep="claude-opus-5-5")
    values: dict[str, Any] = dict(
        single_tenant=True, default_tenant_name=TENANT_NAME, unknown_resolve_delay_seconds=0, secret_key=SecretStr(generate_key()), data_provider="fake",
        archive_dir=str(tmp_path / "archive"), backup_dir=str(tmp_path / "backups"), vault_file=str(tmp_path / "v.json"), supervisors_enabled=False, public_base_url="http://test",
    )  # fmt: skip
    values.setdefault("database_url", db.url)
    values.update(settings)
    cfg = load_settings(**values)
    vault = build_vault(cfg)  # the production path: envelope encryption, file at cfg.vault_file
    stack = build_stack(
        cfg,
        db,
        clock=clock,
        ids=SequentialIdGenerator(5_000_000),
        vault=vault,
        llm=fake,
        archive=InMemoryArchive(),
    )
    app = create_app(cfg, db=db, stack=stack, run_background=background)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("203.0.113.9", 5000)),
            base_url="http://test",
        ) as client,
    ):
        yield Rig(stack, app, client, clock, fake)


_ = (ANALYST_OK, judge_json)
