"""Module 5 DoD: webhook -> trigger engine -> context -> 4 analysts -> judge -> risk -> verdict persisted, offline, via the API."""

from __future__ import annotations

import json
import socket
import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from app.api.main import create_app
from app.core.clock import FakeClock
from app.core.config import load_settings
from app.llm.errors import LLMUnavailable
from app.platform.db import models as m
from app.platform.db.session import Database
from app.platform.vault_local import LocalEncryptedVault, generate_key
from app.triggers.auth import HEADER_TOKEN
from app.triggers.queue import TriggerJob
from app.triggers.runtime import build_runtime
from tests.pipe_rig import NOW, TENANT, PipeRig, skill_text


class Stack:
    def __init__(self, rig: PipeRig, client: httpx.AsyncClient, runtime: object) -> None:
        self.rig, self.client, self.rt = rig, client, runtime

    async def fire(self) -> dict:
        cred = (
            await self.client.post(
                "/api/v1/webhook-credentials", json={"label": "tv", "mode": "token"}
            )
        ).json()
        alert = {
            "strategy": "gold",
            "ticker": "OANDA:XAUUSD",
            "interval": "15",
            "action": "buy",
            "time": "2026-01-05T11:45:00Z",
        }
        r = await self.client.post(
            f"/api/v1/webhooks/{cred['credential_id']}",
            content=json.dumps(alert).encode(),
            headers={HEADER_TOKEN: cred["secret"]},
        )
        assert r.status_code == 202, r.text
        trigger_id = uuid.UUID(r.json()["trigger_id"])
        await self.rt.dispatcher.handle(TriggerJob(TENANT, trigger_id))  # type: ignore[attr-defined]
        return {
            "trigger_id": trigger_id,
            "detail": (await self.client.get(f"/api/v1/triggers/{trigger_id}")).json(),
        }


@pytest.fixture
async def stack(
    sqlite_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Stack]:
    clock = FakeClock(NOW)
    rig = await PipeRig(sqlite_db, clock).setup()
    settings = load_settings(single_tenant=True, default_tenant_name="acme")
    from app.api.metrics import Metrics

    probe = Metrics()
    vault = LocalEncryptedVault(tmp_path / "v.json", SecretStr(generate_key()))
    runtime = build_runtime(
        settings, sqlite_db, probe.registry, clock=clock, vault=vault, processor=rig.pipeline
    )
    app = create_app(settings, db=sqlite_db, runtime=runtime, bootstrap=False)
    app.state.metrics = probe
    import app.api.deps as deps

    monkeypatch.setattr(deps, "default_tenant_id", lambda name="default": TENANT)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, client=("203.0.113.9", 5000)),
            base_url="http://t",
        ) as client,
    ):
        yield Stack(rig, client, runtime)


async def test_a_webhook_alert_becomes_a_persisted_verdict_with_versions_and_cost_without_any_network(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_network(*a: object, **k: object) -> None:
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    out = await stack.fire()
    assert out["detail"]["status"] == "judged"
    d = await stack.rig.decision(out["trigger_id"])
    assert d.take is True and d.confidence == 78
    assert (
        d.prompt_version == "judge@1.0.0"
        and d.model_id == "claude-opus-5-5"
        and d.skill_versions[0]["version"] == "1.0.0"
    )
    assert d.verdict["cost"]["calls"] == 5 and float(d.verdict["cost"]["usd"]) > 0
    assert (
        len(await stack.rig.rows(m.AgentReportRow)) == 4
        and len(await stack.rig.rows(m.RiskDecisionRow)) == 1
    )
    history = [h["to"] for h in out["detail"]["history"]]
    assert history[0] == "received" and history[-1] == "judged"


async def test_killing_one_analyst_still_yields_a_verdict_end_to_end(stack: Stack) -> None:
    stack.rig.llm.fail["macro"] = LLMUnavailable("down")
    out = await stack.fire()
    d = await stack.rig.decision(out["trigger_id"])
    assert (
        out["detail"]["status"] == "judged"
        and d.take is True
        and d.verdict["analysts"]["macro"]["failed"] is True
    )


async def test_a_new_skill_version_changes_the_next_webhook_run_and_is_traceable(
    stack: Stack,
) -> None:
    first = await stack.fire()
    await stack.rig.skills.add_version(TENANT, skill_text("1.1.0"), author="user:1")
    # a different bar so the dedupe key differs
    cred = (
        await stack.client.post(
            "/api/v1/webhook-credentials", json={"label": "tv2", "mode": "token"}
        )
    ).json()
    alert = {
        "strategy": "gold",
        "ticker": "OANDA:XAUUSD",
        "interval": "15",
        "action": "buy",
        "time": "2026-01-05T11:30:00Z",
    }
    r = await stack.client.post(
        f"/api/v1/webhooks/{cred['credential_id']}",
        content=json.dumps(alert).encode(),
        headers={HEADER_TOKEN: cred["secret"]},
    )
    await stack.rt.dispatcher.handle(TriggerJob(TENANT, uuid.UUID(r.json()["trigger_id"])))  # type: ignore[attr-defined]
    d1, d2 = (
        await stack.rig.decision(first["trigger_id"]),
        await stack.rig.decision(uuid.UUID(r.json()["trigger_id"])),
    )
    assert (d1.skill_versions[0]["version"], d2.skill_versions[0]["version"]) == (
        "1.0.0",
        "1.1.0",
    ) and d1.context_hash != d2.context_hash


async def test_a_shadow_strategy_is_judged_but_never_executed_even_when_everything_would_approve(
    stack: Stack,
) -> None:
    from sqlalchemy import update

    from app.core.enums import CalibrationStatus

    stack.rig.calibration.value = CalibrationStatus.CALIBRATED
    async with stack.rig.db.session(TENANT) as s:
        await s.execute(
            update(m.Strategy).values(
                trigger_mode="shadow", config={"broker_key": "paper-1", "execution_mode": "auto"}
            )
        )
    out = await stack.fire()
    assert out["detail"]["status"] == "judged" and stack.rig.broker.calls == []
    d = await stack.rig.decision(out["trigger_id"])
    assert d.take is True
