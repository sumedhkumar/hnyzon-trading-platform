"""The Module 8 wiring: vault / auth / region factories, the broker factory, plan limits on trigger intake, settings validation."""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import SecretStr

from app.brokers.bybit import BybitBroker
from app.brokers.dhan import DhanBroker
from app.brokers.errors import BrokerError
from app.brokers.factory import account_key, default_factory, vault_refs
from app.brokers.mt5 import Mt5Broker
from app.core.clock import FakeClock
from app.core.config import load_settings
from app.core.enums import Environment, Venue
from app.core.errors import ConfigError
from app.core.instruments import InstrumentMaster
from app.platform.auth import JwtAuth, LocalAuth, NoAuth
from app.platform.auth_factory import build_auth
from app.platform.compliance import ComplianceError, legal_text, region_policy
from app.platform.db import models as m
from app.platform.db.session import Database
from app.platform.vault_envelope import AwsKms, EnvelopeVault
from app.platform.vault_factory import build_kms, build_vault
from app.platform.vault_local import LocalEncryptedVault, UnconfiguredVault, generate_key
from tests.safety.test_degraded_modes import strategy_with
from tests.stack_rig import TENANT, make_rig

# ---- vault factory ------------------------------------------------------------------------------------------------------------------------


async def test_the_vault_is_envelope_encrypted_and_a_legacy_file_is_migrated_on_first_use(
    tmp_path: Path,
) -> None:
    key = generate_key()
    legacy = LocalEncryptedVault(tmp_path / "v.json", SecretStr(key))
    await legacy.put_secret("telegram:bot_token", "legacy-token-value-0123456789")
    settings = load_settings(secret_key=SecretStr(key), vault_file=str(tmp_path / "v.json"))
    vault = build_vault(settings)
    assert isinstance(vault, EnvelopeVault)
    assert await vault.get_secret("telegram:bot_token") == "legacy-token-value-0123456789"
    assert json.loads((tmp_path / "v.json").read_text())["version"] == 2
    assert (tmp_path / "v.json.legacy").exists()  # the original is kept next to it


def test_without_a_master_key_the_vault_fails_closed(tmp_path: Path) -> None:
    assert isinstance(
        build_vault(load_settings(vault_file=str(tmp_path / "v.json"))), UnconfiguredVault
    )


def test_aws_kms_is_selected_by_settings_and_needs_a_key_arn() -> None:
    with pytest.raises(ConfigError, match="AWS_KMS_KEY_ARN"):
        load_settings(kms_provider="aws")

    class Client:
        def encrypt(self, **kw: object) -> dict[str, bytes]:
            return {"CiphertextBlob": b"x"}

        def decrypt(self, **kw: object) -> dict[str, bytes]:
            return {"Plaintext": b"x"}

    kms = build_kms(
        load_settings(kms_provider="aws", aws_kms_key_arn="arn:aws:kms:eu-1:1:key/abc"),
        aws_client=Client(),
    )
    assert isinstance(kms, AwsKms) and kms.key_id.endswith("key/abc")


def test_aws_kms_without_boto3_is_a_clear_configuration_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib

    def refuse(name: str) -> object:
        raise ImportError(name)

    monkeypatch.setattr(importlib, "import_module", refuse)
    with pytest.raises(ConfigError, match="boto3"):
        build_kms(load_settings(kms_provider="aws", aws_kms_key_arn="arn:x"))


# ---- auth factory -------------------------------------------------------------------------------------------------------------------------


async def test_the_configured_auth_provider_is_built(sqlite_db: Database, clock: FakeClock) -> None:
    from app.core.clock import SequentialIdGenerator

    ids = SequentialIdGenerator(1)
    none, local_none = build_auth(load_settings(), sqlite_db, clock, ids)
    assert isinstance(none, NoAuth) and local_none is None
    provider, local = build_auth(load_settings(auth_mode="local"), sqlite_db, clock, ids)
    assert isinstance(provider, LocalAuth) and provider is local
    jwt, no_local = build_auth(
        load_settings(
            auth_mode="jwt", jwt_issuer="https://i", jwt_audience="a", jwt_jwks_url="https://i/jwks"
        ),
        sqlite_db,
        clock,
        ids,
    )
    assert isinstance(jwt, JwtAuth) and no_local is None


def test_settings_that_cannot_work_are_refused_at_start() -> None:
    with pytest.raises(ConfigError, match="JWT_ISSUER"):
        load_settings(auth_mode="jwt")
    with pytest.raises(ConfigError, match="AUTH_MODE=none"):
        load_settings(single_tenant=False)


# ---- region flags and legal text ------------------------------------------------------------------------------------------------------------------


def test_operator_region_flags_override_the_shipped_defaults() -> None:
    policy = region_policy({"IN_LIVE_DHAN": True, "GB_LIVE_BYBIT": False}, self_host=True)
    assert policy.decide("IN", "dhan", {})[0] is True  # cleared by the operator
    assert policy.decide("IN", "bybit", {})[0] is False  # the rest of India stays off
    assert policy.decide("GB", "bybit", {}) == (False, "switched off by the operator's region flag")
    assert policy.decide("GB", "mt5", {})[0] is True
    with pytest.raises(ComplianceError, match="IN_LIVE_DHAN"):
        region_policy({"nonsense": True}, self_host=True)


def test_legal_text_is_served_from_the_configured_folder(tmp_path: Path) -> None:
    (tmp_path / "risk-disclosure.md").write_text("custom text")
    assert legal_text(tmp_path, "risk_disclosure") == "custom text"
    with pytest.raises(ComplianceError, match="not installed"):
        legal_text(tmp_path, "terms")
    with pytest.raises(ComplianceError, match="unknown document"):
        legal_text(tmp_path, "nope")
    assert (
        "not investment advice" in legal_text(None, "risk_disclosure").lower()
    )  # the bundled drafts


# ---- broker factory ---------------------------------------------------------------------------------------------------------------------------


async def test_the_broker_factory_builds_each_adapter_from_vault_references(
    tmp_path: Path, clock: FakeClock
) -> None:
    key = SecretStr(generate_key())
    vault = LocalEncryptedVault(tmp_path / "v.json", key)
    factory = default_factory(clock, vault, InstrumentMaster.from_yaml())
    account = uuid.uuid4()
    for venue, expected in (
        (Venue.BYBIT, BybitBroker),
        (Venue.DHAN, DhanBroker),
        (Venue.MT5, Mt5Broker),
    ):
        broker = factory(
            venue,
            Environment.DEMO,
            TENANT,
            vault_refs(venue, account),
        )
        assert isinstance(broker, expected)
    with pytest.raises(BrokerError, match="no adapter"):
        factory(Venue.PAPER, Environment.PAPER, TENANT, {})
    assert account_key(Venue.BYBIT, account).startswith("bybit-") and set(
        vault_refs(Venue.MT5, account)
    ) == {"login", "password", "server"}


# ---- plan limits on trigger intake ----------------------------------------------------------------------------------------------------------------


async def test_a_spent_plan_queues_the_trigger_with_the_reason_instead_of_dropping_it(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        sid = await strategy_with(rig)
        await rig.stack.quotas.set_plan(TENANT, "free")
        assert await rig.stack.quotas.ai_stop_reason(TENANT) is None
        async with rig.stack.db.session(TENANT) as s:  # the day's AI allowance is already spent
            s.add(
                m.LlmUsage(
                    id=uuid.uuid4(),
                    tenant_id=TENANT,
                    agent="judge",
                    model_id="claude-opus-5-5",
                    input_tokens=1,
                    output_tokens=1,
                    cost_usd=Decimal("0.60"),
                    created_at=rig.clock.now(),
                )
            )
        reason = await rig.stack.quotas.ai_stop_reason(TENANT)
        assert reason is not None and "AI spend cap" in reason
        response = await rig.client.post(
            "/api/v1/triggers",
            json={"strategy": sid, "instrument": "XAUUSD", "timeframe": "M15", "direction": "buy"},
        )
        out = response.json()
        assert out["outcome"] == "queued"
        detail = await rig.get(f"/api/v1/triggers/{out['trigger_id']}")
        assert detail["status"] == "queued" and "AI spend cap" in (detail["status_reason"] or "")
        # a plan with room again lets the next day's trigger through
        await rig.stack.quotas.set_plan(TENANT, "self_host")
        assert await rig.stack.quotas.ai_stop_reason(TENANT) is None


async def test_the_daily_trigger_allowance_is_reported_when_used_up(
    sqlite_db: Database, tmp_path: Path
) -> None:
    async with make_rig(sqlite_db, tmp_path) as rig:
        sid = await strategy_with(rig)
        await rig.stack.quotas.set_plan(TENANT, "free")
        async with rig.stack.db.session(TENANT) as s:
            for n in range(50):
                s.add(
                    m.TriggerEventRow(
                        id=uuid.uuid4(),
                        tenant_id=TENANT,
                        strategy_id=uuid.UUID(sid),
                        instrument="XAUUSD",
                        timeframe="M15",
                        source="manual",
                        mode="shadow",
                        dedupe_key=f"k{n}",
                        received_at=rig.clock.now(),
                    )
                )
        reason = await rig.stack.quotas.ai_stop_reason(TENANT)
        assert reason is not None and "50 triggers a day" in reason
