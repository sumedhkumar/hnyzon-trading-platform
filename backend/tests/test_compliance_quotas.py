"""FR-M11-05/06/08: compliance gates, region policy, plans and quotas, billing signatures."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from app.core.clock import FakeClock, SequentialIdGenerator
from app.core.errors import ConfigError
from app.platform.billing import BillingError, RazorpayBilling, StripeBilling
from app.platform.bootstrap import ensure_default_tenant
from app.platform.compliance import (
    DOCUMENTS,
    ComplianceError,
    ComplianceService,
    RegionPolicy,
    suggest_jurisdiction,
)
from app.platform.db.models import BrokerAccount, Strategy
from app.platform.db.session import Database
from app.platform.quotas import DEFAULT_PLANS, QuotaExceeded, QuotaService, load_plans

USER = uuid.UUID(int=42)


async def _compliance(
    db: Database, clock: FakeClock, *, self_host: bool = True
) -> tuple[ComplianceService, uuid.UUID]:
    tenant = await ensure_default_tenant(db, clock)
    return ComplianceService(
        db, clock, SequentialIdGenerator(100), RegionPolicy(default_allowed=self_host)
    ), tenant


async def _accept_all(service: ComplianceService, tenant: uuid.UUID) -> None:
    for name, version in DOCUMENTS.items():
        await service.accept(tenant, USER, name, version, actor="user:x")


# ---- region policy (pure) -----------------------------------------------------------------------------------------------------------------
def test_the_region_policy_fails_closed() -> None:
    policy = RegionPolicy(default_allowed=False)
    assert policy.decide(None, "bybit", {})[0] is False
    assert (
        policy.decide("GB", "bybit", {})[0] is False
    )  # the managed edition clears nothing by default
    assert (
        RegionPolicy(default_allowed=True).decide("GB", "bybit", {})[0] is True
    )  # the self-host edition allows unlisted regions
    allowed, reason = RegionPolicy(default_allowed=True).decide("IN", "dhan", {})
    assert not allowed and "counsel" in reason  # India stays off in both editions
    cleared, why = policy.decide(
        "IN", "dhan", {"live:dhan": {"allowed": True, "reference": "memo 7"}}
    )
    assert cleared and "memo 7" in why
    assert (
        policy.decide("IN", "dhan", {"live:dhan": {"allowed": "yes"}})[0] is False
    )  # only a literal True clears


def test_a_country_hint_comes_from_headers_or_timezone_and_is_never_trusted_blindly() -> None:
    assert suggest_jurisdiction({"cf-ipcountry": "in"}) == "IN"
    assert suggest_jurisdiction({"cf-ipcountry": "XX1"}, "Asia/Kolkata") == "IN"
    assert suggest_jurisdiction({}, "Europe/London") == "GB"
    assert suggest_jurisdiction({}, "Mars/Base") is None
    assert suggest_jurisdiction({}) is None


# ---- the service ---------------------------------------------------------------------------------------------------------------------------
async def test_live_needs_documents_a_jurisdiction_and_a_cleared_region(
    sqlite_db: Database, clock: FakeClock
) -> None:
    service, tenant = await _compliance(sqlite_db, clock)
    reasons = await service.live_blockers(tenant, "bybit")
    assert len(reasons) == 3  # terms, risk disclosure, jurisdiction
    await _accept_all(service, tenant)
    assert await service.live_blockers(tenant, "bybit") == ["declare the country you trade from"]
    await service.declare_jurisdiction(tenant, "gb", actor="user:x")
    assert await service.live_blockers(tenant, "bybit") == []
    await service.declare_jurisdiction(tenant, "IN", actor="user:x")
    assert (
        await service.live_blockers(tenant, "dhan")
        and "counsel" in (await service.live_blockers(tenant, "dhan"))[0]
    )


async def test_a_stale_or_unknown_document_cannot_be_accepted(
    sqlite_db: Database, clock: FakeClock
) -> None:
    service, tenant = await _compliance(sqlite_db, clock)
    with pytest.raises(ComplianceError, match="current version"):
        await service.accept(tenant, USER, "terms", "1999-01-01", actor="user:x")
    with pytest.raises(ComplianceError, match="unknown"):
        await service.accept(tenant, USER, "bogus", "1", actor="user:x")
    await service.accept(tenant, USER, "terms", DOCUMENTS["terms"], actor="user:x")
    await service.accept(tenant, USER, "terms", DOCUMENTS["terms"], actor="user:x")  # idempotent


async def test_a_new_document_version_invalidates_old_acceptances(
    sqlite_db: Database, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, tenant = await _compliance(sqlite_db, clock)
    await _accept_all(service, tenant)
    await service.declare_jurisdiction(tenant, "GB", actor="user:x")
    assert await service.live_blockers(tenant, "bybit") == []
    monkeypatch.setitem(DOCUMENTS, "risk_disclosure", "2027-01-01")
    reasons = await service.live_blockers(tenant, "bybit")
    assert len(reasons) == 1 and "2027-01-01" in reasons[0]


async def test_a_jurisdiction_must_be_a_country_code(sqlite_db: Database, clock: FakeClock) -> None:
    service, tenant = await _compliance(sqlite_db, clock)
    for bad in ("", "USA", "1A", "u s"):
        with pytest.raises(ComplianceError):
            await service.declare_jurisdiction(tenant, bad, actor="user:x")


async def test_an_operator_override_needs_a_reference_and_can_be_withdrawn(
    sqlite_db: Database, clock: FakeClock
) -> None:
    service, tenant = await _compliance(sqlite_db, clock, self_host=False)
    await _accept_all(service, tenant)
    with pytest.raises(ComplianceError, match="jurisdiction"):
        await service.set_override(
            tenant, "bybit", True, "counsel memo 2026-11-02", actor="user:ops"
        )
    await service.declare_jurisdiction(tenant, "GB", actor="user:x")
    assert await service.live_blockers(tenant, "bybit")  # the managed edition: not cleared yet
    with pytest.raises(ComplianceError, match="where the clearance"):
        await service.set_override(tenant, "bybit", True, "ok", actor="user:ops")
    await service.set_override(tenant, "bybit", True, "counsel memo 2026-11-02", actor="user:ops")
    assert await service.live_blockers(tenant, "bybit") == []
    assert await service.live_blockers(tenant, "mt5")  # clearance is per venue
    await service.set_override(tenant, "bybit", False, "", actor="user:ops")
    assert await service.live_blockers(tenant, "bybit")


async def test_the_status_lists_documents_flags_and_a_mismatch_warning(
    sqlite_db: Database, clock: FakeClock
) -> None:
    service, tenant = await _compliance(sqlite_db, clock)
    await service.declare_jurisdiction(tenant, "GB", actor="user:x")
    status = await service.status(tenant, detected="IN")
    assert (
        status["jurisdiction_mismatch"] is True and "not investment advice" in status["disclaimer"]
    )
    assert {d["document"] for d in status["documents"]} == set(DOCUMENTS)
    assert {row["venue"] for row in status["live"]} == {"mt5", "dhan", "bybit"}
    assert all(not row["allowed"] for row in status["live"])


# ---- plans and quotas ---------------------------------------------------------------------------------------------------------------------
def test_plans_load_from_yaml_and_a_malformed_file_is_a_startup_error(tmp_path: Path) -> None:
    assert load_plans(None) == DEFAULT_PLANS
    good = tmp_path / "plans.yaml"
    good.write_text(
        "plans:\n  tiny:\n    max_strategies: 1\n    max_brokers: 0\n    max_triggers_per_day: 5\n    max_llm_usd_per_day: '0.10'\n"
        "    max_replay_runs_per_month: 0\n    live_trading: false\n"
    )
    plans = load_plans(good)
    assert plans["tiny"].max_llm_usd_per_day == Decimal("0.10") and "self_host" in plans
    bad = tmp_path / "bad.yaml"
    bad.write_text("plans:\n  x:\n    max_strategies: 1\n")
    with pytest.raises(ConfigError, match="exactly"):
        load_plans(bad)
    worse = tmp_path / "worse.yaml"
    worse.write_text(
        "plans:\n  x: {max_strategies: a, max_brokers: 1, max_triggers_per_day: 1, max_llm_usd_per_day: 1, max_replay_runs_per_month: 1, live_trading: true}\n"
    )
    with pytest.raises(ConfigError, match="non-numeric"):
        load_plans(worse)
    with pytest.raises(ConfigError, match="unreadable"):
        load_plans(tmp_path / "missing.yaml")


async def _quota(db: Database, clock: FakeClock) -> tuple[QuotaService, uuid.UUID]:
    tenant = await ensure_default_tenant(db, clock)
    return QuotaService(db, clock, DEFAULT_PLANS), tenant


async def test_the_free_plan_limits_strategies_brokers_and_live_trading(
    sqlite_db: Database, clock: FakeClock
) -> None:
    quotas, tenant = await _quota(sqlite_db, clock)
    await quotas.check_strategy(tenant)  # self-host: unlimited
    await quotas.set_plan(tenant, "free")
    assert not await quotas.allows_live(tenant)
    async with sqlite_db.session(tenant) as s:
        for n in range(2):
            s.add(
                Strategy(
                    id=uuid.UUID(int=500 + n),
                    tenant_id=tenant,
                    name=f"s{n}",
                    instrument="XAUUSD",
                    timeframe="M15",
                    created_at=clock.now(),
                )
            )
    with pytest.raises(QuotaExceeded, match="2 strategies"):
        await quotas.check_strategy(tenant)
    with pytest.raises(QuotaExceeded, match="paper-only"):
        await quotas.check_broker(tenant, live=True)
    await quotas.check_broker(tenant, live=False)
    async with sqlite_db.session(tenant) as s:
        s.add(
            BrokerAccount(
                id=uuid.UUID(int=600),
                tenant_id=tenant,
                venue="bybit",
                env="demo",
                label="x",
                created_at=clock.now(),
            )
        )
    with pytest.raises(QuotaExceeded, match="1 linked"):
        await quotas.check_broker(tenant, live=False)
    assert (await quotas.usage(tenant))["brokers"] == 1


async def test_unknown_plan_names_get_the_free_plan_and_cannot_be_set(
    sqlite_db: Database, clock: FakeClock
) -> None:
    quotas, tenant = await _quota(sqlite_db, clock)
    with pytest.raises(QuotaExceeded, match="unknown plan"):
        await quotas.set_plan(tenant, "platinum")
    async with sqlite_db.session(tenant) as s:
        from app.platform.db.models import Tenant

        row = await s.get(Tenant, tenant)
        assert row is not None
        row.plan = "retired-plan"
    assert (await quotas.plan_of(tenant)).name == "free"  # never silently unlimited


async def test_the_llm_cap_is_the_smaller_of_the_ask_and_the_plan(
    sqlite_db: Database, clock: FakeClock
) -> None:
    quotas, tenant = await _quota(sqlite_db, clock)
    assert await quotas.llm_cap(tenant, Decimal("5")) == Decimal(
        "5"
    )  # self-host: whatever the strategy asked
    await quotas.set_plan(tenant, "free")
    assert await quotas.llm_cap(tenant, Decimal("5")) == Decimal("0.50")
    assert await quotas.llm_cap(tenant, Decimal("0.10")) == Decimal("0.10")


async def test_triggers_stop_at_the_daily_allowance(sqlite_db: Database, clock: FakeClock) -> None:
    from app.platform.db.models import TriggerEventRow

    quotas, tenant = await _quota(sqlite_db, clock)
    await quotas.set_plan(tenant, "free")
    async with sqlite_db.session(tenant) as s:
        s.add(
            Strategy(
                id=uuid.UUID(int=700),
                tenant_id=tenant,
                name="s",
                instrument="XAUUSD",
                timeframe="M15",
                created_at=clock.now(),
            )
        )
    assert await quotas.triggers_allowed(tenant)
    async with sqlite_db.session(tenant) as s:
        for n in range(50):
            s.add(
                TriggerEventRow(
                    id=uuid.UUID(int=800 + n),
                    tenant_id=tenant,
                    strategy_id=uuid.UUID(int=700),
                    instrument="XAUUSD",
                    timeframe="M15",
                    source="manual",
                    mode="shadow",
                    dedupe_key=f"k{n}",
                    received_at=clock.now(),
                )
            )
    assert not await quotas.triggers_allowed(tenant)


# ---- billing signatures ---------------------------------------------------------------------------------------------------------------------
def _stripe(**kw: object) -> StripeBilling:
    return StripeBilling(SecretStr("sk_test_x"), SecretStr("whsec_test"), {"pro": "price_1"}, **kw)  # type: ignore[arg-type]


def _stripe_headers(
    body: bytes, secret: str = "whsec_test", at: float | None = None
) -> dict[str, str]:
    t = str(int(at if at is not None else time.time()))
    sig = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return {"stripe-signature": f"t={t},v1={sig}"}


def test_stripe_events_are_trusted_only_when_correctly_signed_and_fresh() -> None:
    tenant = str(uuid.UUID(int=5))
    body = json.dumps(
        {
            "id": "evt_1",
            "type": "checkout.session.completed",
            "data": {"object": {"metadata": {"tenant_id": tenant, "plan": "pro"}}},
        }
    ).encode()
    event = _stripe().verify_and_parse(body, _stripe_headers(body))
    assert (event.kind, event.tenant_id, event.plan, event.event_id) == (
        "subscription_active",
        tenant,
        "pro",
        "evt_1",
    )
    cancelled = json.dumps(
        {
            "id": "evt_2",
            "type": "customer.subscription.deleted",
            "data": {"object": {"metadata": {"tenant_id": tenant}}},
        }
    ).encode()
    assert (
        _stripe().verify_and_parse(cancelled, _stripe_headers(cancelled)).kind
        == "subscription_cancelled"
    )
    other = json.dumps({"id": "evt_3", "type": "invoice.paid", "data": {"object": {}}}).encode()
    assert _stripe().verify_and_parse(other, _stripe_headers(other)).kind == "ignored"
    with pytest.raises(BillingError, match="does not match"):
        _stripe().verify_and_parse(body, _stripe_headers(body, secret="whsec_other"))
    with pytest.raises(BillingError, match="too old"):
        _stripe().verify_and_parse(body, _stripe_headers(body, at=time.time() - 3600))
    with pytest.raises(BillingError, match="malformed"):
        _stripe().verify_and_parse(body, {})
    with pytest.raises(BillingError, match="not configured"):
        StripeBilling(None, None, {}).verify_and_parse(body, _stripe_headers(body))
    with pytest.raises(BillingError, match="does not match"):  # a tampered body
        _stripe().verify_and_parse(body + b" ", _stripe_headers(body))


def test_razorpay_events_need_the_hmac_header() -> None:
    razor = RazorpayBilling("rzp_test", SecretStr("secret"), SecretStr("whsec"), {"pro": "plan_1"})
    tenant = str(uuid.UUID(int=5))
    body = json.dumps(
        {
            "event": "subscription.activated",
            "payload": {
                "subscription": {
                    "entity": {"id": "sub_1", "notes": {"tenant_id": tenant, "plan": "pro"}}
                }
            },
        }
    ).encode()
    good = hmac.new(b"whsec", body, hashlib.sha256).hexdigest()
    event = razor.verify_and_parse(body, {"x-razorpay-signature": good})
    assert (event.kind, event.tenant_id, event.plan) == ("subscription_active", tenant, "pro")
    with pytest.raises(BillingError):
        razor.verify_and_parse(body, {"x-razorpay-signature": "0" * 64})
    with pytest.raises(BillingError, match="not configured"):
        RazorpayBilling(None, None, None, {}).verify_and_parse(body, {})


async def test_checkout_sessions_are_requested_with_the_tenant_and_plan() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "stripe" in str(request.url):
            return httpx.Response(200, json={"url": "https://checkout.stripe.test/s"})
        return httpx.Response(200, json={"short_url": "https://rzp.test/p"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    stripe = StripeBilling(SecretStr("sk_test_x"), SecretStr("w"), {"pro": "price_1"}, client)
    assert (
        await stripe.checkout_url("t1", "pro", "https://ok", "https://no")
        == "https://checkout.stripe.test/s"
    )
    assert b"metadata%5Btenant_id%5D=t1" in seen[0].content
    razor = RazorpayBilling("id", SecretStr("sec"), SecretStr("w"), {"pro": "plan_1"}, client)
    assert await razor.checkout_url("t1", "pro", "", "") == "https://rzp.test/p"
    with pytest.raises(BillingError, match="not configured"):
        await stripe.checkout_url("t1", "enterprise", "", "")

    refusing = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(402)))
    with pytest.raises(BillingError, match="402"):
        await StripeBilling(SecretStr("k"), SecretStr("w"), {"pro": "p"}, refusing).checkout_url(
            "t", "pro", "", ""
        )
    with pytest.raises(BillingError, match="402"):
        await RazorpayBilling(
            "i", SecretStr("s"), SecretStr("w"), {"pro": "p"}, refusing
        ).checkout_url("t", "pro", "", "")
    empty = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    with pytest.raises(BillingError, match="no checkout"):
        await StripeBilling(SecretStr("k"), SecretStr("w"), {"pro": "p"}, empty).checkout_url(
            "t", "pro", "", ""
        )
    with pytest.raises(BillingError, match="no payment"):
        await RazorpayBilling(
            "i", SecretStr("s"), SecretStr("w"), {"pro": "p"}, empty
        ).checkout_url("t", "pro", "", "")


def test_the_shipped_plans_file_matches_the_built_in_plans() -> None:
    shipped = load_plans(Path(__file__).resolve().parents[2] / "config" / "plans.yaml")
    assert shipped == DEFAULT_PLANS
