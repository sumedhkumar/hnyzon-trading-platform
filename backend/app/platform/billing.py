"""Billing seams (FR-M11-05): Stripe (global) and Razorpay (India) behind one protocol.

What is real here: webhook *signature verification* for both providers (the part that must be right before any plan change is trusted),
the mapping from a verified event to a plan change, and checkout-session creation through an injectable HTTP client. What is not:
no account with either provider was used, so the request shapes follow their public documentation and are exercised with mock
transports only (``docs/module-8-checklist.md`` lists this as unverified against the live services).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from pydantic import SecretStr

from app.core.errors import HnyzonError

STRIPE_TOLERANCE_SECONDS = 300


class BillingError(HnyzonError):
    code = "billing_error"
    status = 400


@dataclass(frozen=True)
class BillingEvent:
    provider: str
    kind: str  # subscription_active | subscription_cancelled | ignored
    tenant_id: str | None
    plan: str | None
    event_id: str


class BillingProvider(Protocol):
    name: str

    def verify_and_parse(
        self, body: bytes, headers: dict[str, str], now: float | None = None
    ) -> BillingEvent: ...

    async def checkout_url(
        self, tenant_id: str, plan: str, success_url: str, cancel_url: str
    ) -> str: ...


def _safe_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


class StripeBilling:
    name = "stripe"

    def __init__(
        self,
        api_key: SecretStr | None,
        webhook_secret: SecretStr | None,
        price_ids: dict[str, str],
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._key, self._secret, self._prices = api_key, webhook_secret, price_ids
        self._client = client or httpx.AsyncClient(timeout=10.0)

    def verify_and_parse(
        self, body: bytes, headers: dict[str, str], now: float | None = None
    ) -> BillingEvent:
        if self._secret is None:
            raise BillingError(
                "the Stripe webhook secret is not configured", missing_input="stripe_webhook_secret"
            )
        header = headers.get("stripe-signature", "")
        parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
        timestamp, signature = parts.get("t", ""), parts.get("v1", "")
        if not timestamp.isdigit() or not signature:
            raise BillingError("missing or malformed Stripe signature")
        if (
            abs((now if now is not None else time.time()) - int(timestamp))
            > STRIPE_TOLERANCE_SECONDS
        ):
            raise BillingError("Stripe signature is too old (replay protection)")
        expected = hmac.new(
            self._secret.get_secret_value().encode(),
            f"{timestamp}.".encode() + body,
            hashlib.sha256,
        ).hexdigest()
        if not _safe_equal(expected, signature):
            raise BillingError("Stripe signature does not match")
        event = json.loads(body)
        obj = (event.get("data") or {}).get("object") or {}
        meta = obj.get("metadata") or {}
        kind = {
            "checkout.session.completed": "subscription_active",
            "customer.subscription.deleted": "subscription_cancelled",
        }.get(event.get("type", ""), "ignored")
        return BillingEvent(
            "stripe", kind, meta.get("tenant_id"), meta.get("plan"), str(event.get("id", ""))
        )

    async def checkout_url(
        self, tenant_id: str, plan: str, success_url: str, cancel_url: str
    ) -> str:
        if self._key is None or plan not in self._prices:
            raise BillingError(
                "Stripe is not configured for this plan", missing_input="stripe_api_key"
            )
        response = await self._client.post(
            "https://api.stripe.com/v1/checkout/sessions",
            auth=(self._key.get_secret_value(), ""),
            data={
                "mode": "subscription", "line_items[0][price]": self._prices[plan], "line_items[0][quantity]": "1", "success_url": success_url,
                "cancel_url": cancel_url, "metadata[tenant_id]": tenant_id, "metadata[plan]": plan,
            },
        )  # fmt: skip
        if response.status_code >= 400:
            raise BillingError(f"Stripe refused the checkout request ({response.status_code})")
        url = response.json().get("url")
        if not isinstance(url, str):
            raise BillingError("Stripe returned no checkout URL")
        return url


class RazorpayBilling:
    name = "razorpay"

    def __init__(
        self,
        key_id: str | None,
        key_secret: SecretStr | None,
        webhook_secret: SecretStr | None,
        plan_ids: dict[str, str],
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._key_id, self._key_secret, self._secret, self._plans = (
            key_id,
            key_secret,
            webhook_secret,
            plan_ids,
        )
        self._client = client or httpx.AsyncClient(timeout=10.0)

    def verify_and_parse(
        self, body: bytes, headers: dict[str, str], now: float | None = None
    ) -> BillingEvent:
        if self._secret is None:
            raise BillingError(
                "the Razorpay webhook secret is not configured",
                missing_input="razorpay_webhook_secret",
            )
        expected = hmac.new(
            self._secret.get_secret_value().encode(), body, hashlib.sha256
        ).hexdigest()
        if not _safe_equal(expected, headers.get("x-razorpay-signature", "")):
            raise BillingError("Razorpay signature does not match")
        event = json.loads(body)
        entity = ((event.get("payload") or {}).get("subscription") or {}).get("entity") or {}
        notes = entity.get("notes") or {}
        kind = {
            "subscription.activated": "subscription_active",
            "subscription.cancelled": "subscription_cancelled",
        }.get(event.get("event", ""), "ignored")
        return BillingEvent(
            "razorpay",
            kind,
            notes.get("tenant_id"),
            notes.get("plan"),
            str(event.get("id") or entity.get("id", "")),
        )

    async def checkout_url(
        self, tenant_id: str, plan: str, success_url: str, cancel_url: str
    ) -> str:
        if self._key_id is None or self._key_secret is None or plan not in self._plans:
            raise BillingError(
                "Razorpay is not configured for this plan", missing_input="razorpay_key"
            )
        response = await self._client.post(
            "https://api.razorpay.com/v1/subscriptions",
            auth=(self._key_id, self._key_secret.get_secret_value()),
            json={"plan_id": self._plans[plan], "total_count": 12, "customer_notify": 1, "notes": {"tenant_id": tenant_id, "plan": plan}},
        )  # fmt: skip
        if response.status_code >= 400:
            raise BillingError(
                f"Razorpay refused the subscription request ({response.status_code})"
            )
        url = response.json().get("short_url")
        if not isinstance(url, str):
            raise BillingError("Razorpay returned no payment link")
        return url


def parse_provider_headers(headers: Any) -> dict[str, str]:
    return {k.lower(): v for k, v in headers.items()}
