"""FR-M12-01/02/03/09: channels, per-event preferences, secret masking, signed one-time links."""

from __future__ import annotations

import asyncio
import json
import smtplib
import uuid
from datetime import timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app.core.clock import FakeClock, SequentialIdGenerator
from app.core.models.ops import Notification, NotificationAction
from app.notifications.approvals import ApprovalService, LinkError
from app.notifications.email import EmailNotifier, build_message
from app.notifications.events import MASK, EventType, NotificationEvent, render
from app.notifications.service import EventPref, NotificationService, PrefsStore
from app.notifications.telegram import LIMIT, NotifierError, TelegramNotifier, format_message
from app.notifications.webpush import PushSubscription, WebPushNotifier
from app.platform.db import models as m
from app.platform.db.session import Database
from app.platform.kv import InMemoryKV
from tests.memory_rig import T0, TENANT, Seeder

D = Decimal
TOKEN = "123456789:AAH-super-secret-bot-token-value-xyz"


def note(**kw: Any) -> Notification:
    base: dict[str, Any] = dict(
        event_type="order_result", title="Order filled", body="XAUUSD buy 0.10", severity="info"
    )
    return Notification(**{**base, **kw})


# ---- rendering and masking (FR-M12-09) ---------------------------------------------------------------------------
def test_free_text_is_scrubbed_and_amounts_can_be_masked() -> None:
    event = NotificationEvent(
        EventType.ORDER_RESULT, "Filled with token=abc123456789", ("api_key: sk-abcdefghijklmnopqrstuvwx", "account 123456789012", "ok"), amounts=(("Risk", D("82.5")), ("P&L", D("-1200.456"))),
    )  # fmt: skip
    shown = render(event)
    assert (
        "abc123456789" not in shown.title
        and "sk-abcdefghijklmnopqrstuvwx" not in shown.body
        and "123456789012" not in shown.body
    )
    assert (
        "Risk: 82.50" in shown.body and "P&L: -1,200.46" in shown.body and shown.severity == "info"
    )
    masked = render(event, mask_amounts=True)
    assert (
        f"Risk: {MASK}" in masked.body and "82.5" not in masked.body and "1,200" not in masked.body
    )


def test_rendering_bounds_the_size_and_names_empty_titles() -> None:
    long = render(NotificationEvent(EventType.KILL_SWITCH, "x" * 500, ("y" * 9000,)))
    assert len(long.title) <= 120 and len(long.body) <= 3500 and long.severity == "critical"
    assert render(NotificationEvent(EventType.WEEKLY_REPORT, "   ")).title == "weekly_report"


# ---- telegram ----------------------------------------------------------------------------------------------------------------
def telegram(
    handler: Any, *, sleeps: list[float] | None = None, token: str = TOKEN
) -> TelegramNotifier:
    async def get_token() -> str:
        return token

    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return TelegramNotifier(
        get_token,
        "42",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        sleep=sleep,
    )


async def test_telegram_sends_html_with_buttons_and_never_puts_the_token_in_the_body() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    n = note(
        title="<b>Buy</b> & go",
        body="a < b",
        severity="critical",
        actions=(NotificationAction(label="Approve", url="https://x/y?a=1&b=2"),),
    )
    await telegram(handler).send(n)
    (req,) = seen
    body = json.loads(req.content)
    assert req.url.path == f"/bot{TOKEN}/sendMessage" and TOKEN not in req.content.decode()
    assert (
        body["chat_id"] == "42"
        and body["parse_mode"] == "HTML"
        and "&lt;b&gt;Buy&lt;/b&gt; &amp; go" in body["text"]
        and "a &lt; b" in body["text"]
    )
    assert body["reply_markup"]["inline_keyboard"] == [
        [{"text": "Approve", "url": "https://x/y?a=1&b=2"}]
    ]
    assert len(format_message(note(body="z" * 9000))) == LIMIT


async def test_telegram_honours_rate_limits_and_retries_server_errors() -> None:
    replies = iter(
        [
            httpx.Response(429, json={"parameters": {"retry_after": 3}}),
            httpx.Response(502),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    sleeps: list[float] = []
    await telegram(lambda r: next(replies), sleeps=sleeps).send(note())
    assert sleeps == [3.0, 2.0]  # the server's retry_after, then our own backoff


async def test_telegram_failures_never_leak_the_token() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            f"cannot reach {request.url}"
        )  # httpx puts the URL (and so the token) in its messages

    with pytest.raises(NotifierError) as down:
        await telegram(refuse).send(note())
    assert (
        TOKEN not in str(down.value)
        and "ConnectError" in str(down.value)
        and "3 attempts" in str(down.value)
    )
    with pytest.raises(NotifierError) as rejected:
        await telegram(
            lambda r: httpx.Response(
                400, json={"description": f"Bad Request: chat not found {TOKEN}"}
            )
        ).send(note())
    assert "400" in str(rejected.value) and TOKEN not in str(rejected.value)
    with pytest.raises(NotifierError, match="not configured"):
        await telegram(lambda r: httpx.Response(200), token="").send(note())
    with pytest.raises(NotifierError, match="after 3 attempts"):
        await telegram(lambda r: httpx.Response(500)).send(note())
    with pytest.raises(NotifierError, match="400"):
        await telegram(lambda r: httpx.Response(400, content=b"not json")).send(note())


# ---- e-mail ------------------------------------------------------------------------------------------------------------------------
def test_email_headers_cannot_be_injected_and_links_are_listed() -> None:
    msg = build_message(
        note(
            title="Filled\r\nBcc: attacker@example.com",
            actions=(NotificationAction(label="Approve", url="https://h/a"),),
        ),
        "me@x.io",
        "you@x.io",
    )
    assert (
        "\n" not in msg["Subject"]
        and "Bcc" not in msg
        and msg["To"] == "you@x.io"
        and msg["Subject"].startswith("[INFO]")
    )
    assert "Approve: https://h/a" in msg.get_content()


async def test_email_goes_through_a_transport_and_failures_hide_details() -> None:
    sent: list[Any] = []
    await EmailNotifier("h", 25, "a@x.io", "b@x.io", transport=sent.append).send(note())
    assert len(sent) == 1

    def boom(_: Any) -> None:
        raise smtplib.SMTPAuthenticationError(535, b"password=hunter2 rejected")

    with pytest.raises(NotifierError) as err:
        await EmailNotifier("h", 25, "a@x.io", "b@x.io", transport=boom).send(note())
    assert "SMTPAuthenticationError" in str(err.value) and "hunter2" not in str(err.value)


async def test_email_uses_starttls_and_the_vault_password(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, Any]] = []

    class FakeSMTP:
        def __init__(self, host: str, port: int, timeout: float) -> None:
            calls.append(("connect", (host, port)))

        def __enter__(self) -> FakeSMTP:
            return self

        def __exit__(self, *a: object) -> None:
            return None

        def starttls(self, context: object) -> None:
            calls.append(("starttls", None))

        def login(self, user: str, password: str) -> None:
            calls.append(("login", (user, password)))

        def send_message(self, message: Any) -> None:
            calls.append(("send", message["To"]))

    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)

    async def password() -> str:
        return "pw-from-vault"

    await EmailNotifier("mail.x.io", 587, "a@x.io", "b@x.io", username="u", password=password).send(
        note()
    )
    assert [c[0] for c in calls] == ["connect", "starttls", "login", "send"] and calls[2][1] == (
        "u",
        "pw-from-vault",
    )


# ---- web push ----------------------------------------------------------------------------------------------------------------------
async def test_web_push_is_a_clear_failure_until_configured_then_reaches_every_subscription() -> (
    None
):
    subs = [
        PushSubscription("https://push/1", "k1", "a1"),
        PushSubscription("https://push/2", "k2", "a2"),
    ]

    async def listing() -> list[PushSubscription]:
        return subs

    unconfigured = WebPushNotifier(listing)
    assert not unconfigured.configured
    with pytest.raises(NotifierError, match="not configured"):
        await unconfigured.send(note())
    delivered: list[str] = []

    def sender(info: dict[str, object], payload: str) -> None:
        if info["endpoint"] == "https://push/2":
            raise RuntimeError("gone")
        delivered.append(json.loads(payload)["title"])

    notifier = WebPushNotifier(listing, sender=sender)
    await notifier.send(note())  # one dead subscription does not fail the send
    assert delivered == ["Order filled"] and notifier.configured

    def dead(info: dict[str, object], payload: str) -> None:
        raise RuntimeError("gone")

    with pytest.raises(NotifierError, match="every subscription"):
        await WebPushNotifier(listing, sender=dead).send(note())


# ---- the service -------------------------------------------------------------------------------------------------------------------
class Recorder:
    def __init__(self, name: str, fail: Exception | None = None) -> None:
        self.name, self.fail, self.sent = name, fail, []  # type: ignore[var-annotated]

    async def send(self, notification: Notification) -> None:
        if self.fail:
            raise self.fail
        self.sent.append(notification)


@pytest.fixture
async def desk(sqlite_db: Database, clock: FakeClock):  # type: ignore[no-untyped-def]
    clock.set(T0)
    seeder = Seeder(sqlite_db)
    await seeder.base()
    ids = SequentialIdGenerator(80_000)
    prefs = PrefsStore(sqlite_db, clock, ids)
    return seeder, prefs, ids


def make_service(
    db: Database, clock: FakeClock, ids: Any, prefs: PrefsStore, channels: dict[str, Any], **kw: Any
) -> NotificationService:
    return NotificationService(db, clock, ids, prefs, channels, **kw)


async def test_defaults_are_safety_on_chatty_off_and_disabled_events_send_nothing(
    desk: Any, sqlite_db: Database, clock: FakeClock
) -> None:
    _, prefs, ids = desk
    tg = Recorder("telegram")
    svc = make_service(sqlite_db, clock, ids, prefs, {"telegram": tg})
    quiet = await svc.emit(TENANT, NotificationEvent(EventType.NEW_DECISION, "A decision"))
    assert quiet.skipped == "disabled" and tg.sent == []
    loud = await svc.emit(
        TENANT, NotificationEvent(EventType.KILL_SWITCH, "Kill switch engaged", ("by user:1",))
    )
    assert loud.delivered and loud.sent == ["telegram"] and tg.sent[0].severity == "critical"
    await prefs.set(TENANT, EventType.NEW_DECISION, EventPref(True, ("telegram",)))
    assert (
        await svc.emit(TENANT, NotificationEvent(EventType.NEW_DECISION, "A decision"))
    ).delivered
    assert (await prefs.all(TENANT))["new_decision"].enabled is True and (await prefs.all(TENANT))[
        "kill_switch"
    ].enabled is True
    with pytest.raises(ValueError, match="unknown channel"):
        await prefs.set(TENANT, EventType.KILL_SWITCH, EventPref(True, ("pigeon",)))
    await prefs.set(TENANT, EventType.KILL_SWITCH, EventPref(False))  # update in place
    assert (
        await svc.emit(TENANT, NotificationEvent(EventType.KILL_SWITCH, "x"))
    ).skipped == "disabled"


async def test_one_failing_channel_does_not_block_the_others_and_every_attempt_is_logged(
    desk: Any, sqlite_db: Database, clock: FakeClock
) -> None:
    _, prefs, ids = desk
    good, bad = Recorder("email"), Recorder("telegram", NotifierError("telegram answered 500"))
    svc = make_service(sqlite_db, clock, ids, prefs, {"telegram": bad, "email": good})
    await prefs.set(
        TENANT,
        EventType.RISK_VETO,
        EventPref(True, ("telegram", "email", "webpush"), mask_amounts=True),
    )
    report = await svc.emit(
        TENANT, NotificationEvent(EventType.RISK_VETO, "Vetoed", amounts=(("Risk", D(99)),))
    )
    assert (
        report.sent == ["email"]
        and "telegram" in report.failed
        and "NotifierError" in report.failed["telegram"]
        and not report.skipped
    )
    assert f"Risk: {MASK}" in good.sent[0].body  # masking applied from the stored preference
    log = await svc.recent(TENANT)
    assert sorted((r.channel, r.status) for r in log) == [("email", "ok"), ("telegram", "failed")]
    assert (
        next(r for r in log if r.channel == "telegram").error
        and next(r for r in log if r.status == "ok").error is None
    )


async def test_the_service_never_raises_into_a_trading_path(
    desk: Any, sqlite_db: Database, clock: FakeClock
) -> None:
    _, prefs, ids = desk

    class Broken(PrefsStore):
        async def get(self, tenant_id: uuid.UUID, event: EventType) -> EventPref:
            raise RuntimeError("database down")

    svc = make_service(
        sqlite_db, clock, ids, Broken(sqlite_db, clock, ids), {"telegram": Recorder("telegram")}
    )
    report = await svc.emit(TENANT, NotificationEvent(EventType.KILL_SWITCH, "x"))
    assert report.failed == {"service": "RuntimeError"} and not report.delivered
    silent = make_service(sqlite_db, clock, ids, prefs, {})
    assert (
        await silent.emit(TENANT, NotificationEvent(EventType.KILL_SWITCH, "x"))
    ).skipped == "no configured channel"


async def test_repeated_events_with_the_same_key_are_throttled(
    desk: Any, sqlite_db: Database, clock: FakeClock
) -> None:
    _, prefs, ids = desk
    tg = Recorder("telegram")
    svc = make_service(
        sqlite_db, clock, ids, prefs, {"telegram": tg}, kv=InMemoryKV(clock), throttle_seconds=60
    )
    event = NotificationEvent(EventType.BROKER_DISCONNECT, "Bybit unreachable", key="bybit")
    assert (await svc.emit(TENANT, event)).delivered
    assert (await svc.emit(TENANT, event)).skipped == "throttled"
    assert (
        await svc.emit(
            TENANT, NotificationEvent(EventType.BROKER_DISCONNECT, "Dhan unreachable", key="dhan")
        )
    ).delivered
    clock.advance(seconds=61)
    assert (await svc.emit(TENANT, event)).delivered and len(tg.sent) == 3


# ---- signed one-time links (FR-M12-03) -----------------------------------------------------------------------------------------
@pytest.fixture
async def approvals(
    desk: Any, sqlite_db: Database, clock: FakeClock
) -> tuple[ApprovalService, uuid.UUID]:
    seeder = desk[0]
    decision = await seeder.trade(r="1")
    service = ApprovalService(
        sqlite_db,
        clock,
        SequentialIdGenerator(81_000),
        SecretStr("link-signing-secret"),
        base_url="https://hnyzon.example/",
    )
    return service, decision


def token_of(action: NotificationAction) -> str:
    return action.url.rsplit("/", 1)[1]


async def test_a_link_can_be_inspected_without_being_used_and_is_consumed_exactly_once(
    approvals: Any,
) -> None:
    service, decision = approvals
    approve, reject = await service.create_links(TENANT, decision)
    assert approve.url.startswith("https://hnyzon.example/api/v1/approvals/") and (
        approve.label,
        reject.label,
    ) == ("Approve", "Reject")
    info = await service.inspect(token_of(approve))
    assert (info.tenant_id, info.decision_id, info.action) == (TENANT, decision, "approve")
    await service.inspect(
        token_of(approve)
    )  # opening it twice (a chat preview, a scanner) burns nothing
    consumed = await service.consume(token_of(approve))
    assert consumed.action == "approve"
    for token in (
        token_of(approve),
        token_of(reject),
    ):  # one decision, one answer: the sibling link is dead too
        with pytest.raises(LinkError) as used:
            await service.consume(token)
        assert used.value.reason == "used"


async def test_two_simultaneous_clicks_cannot_both_win(approvals: Any) -> None:
    service, decision = approvals
    approve, _ = await service.create_links(TENANT, decision)
    results = await asyncio.gather(
        service.consume(token_of(approve)),
        service.consume(token_of(approve)),
        return_exceptions=True,
    )
    assert (
        sum(isinstance(r, LinkError) for r in results) == 1
        and sum(not isinstance(r, Exception) for r in results) == 1
    )


async def test_links_expire_and_cannot_be_forged_or_repointed(
    approvals: Any, clock: FakeClock, sqlite_db: Database
) -> None:
    service, decision = approvals
    approve, reject = await service.create_links(TENANT, decision)
    token = token_of(approve)
    tenant_hex, link_hex, nonce, signature = token.split(".")
    for bad, reason in (
        (f"{tenant_hex}.{link_hex}.{nonce}.{signature[:-2]}AA", "forged"),
        (f"{tenant_hex}.{link_hex}.other-nonce.{signature}", "forged"),
        (f"{tenant_hex}.{uuid.uuid4().hex}.{nonce}.{signature}", "unknown"),
        ("only.three.parts", "malformed"),
        ("zz.zz.zz.zz", "malformed"),
    ):
        with pytest.raises(LinkError) as err:
            await service.inspect(bad)
        assert err.value.reason == reason
    swapped = token_of(reject).split(".")
    with pytest.raises(LinkError) as err:  # the reject link's id with the approve link's signature
        await service.inspect(".".join([swapped[0], swapped[1], swapped[2], signature]))
    assert err.value.reason == "forged"
    clock.advance(minutes=31)
    with pytest.raises(LinkError) as expired:
        await service.consume(token)
    assert expired.value.reason == "expired"
    other = ApprovalService(
        sqlite_db,
        clock,
        SequentialIdGenerator(82_000),
        SecretStr("a-different-secret"),
        base_url="https://x",
    )
    fresh, _ = await service.create_links(TENANT, decision)
    with pytest.raises(LinkError) as foreign:
        await other.inspect(token_of(fresh))
    assert foreign.value.reason == "forged"  # a token signed with another secret is worthless


async def test_the_service_attaches_links_to_approval_events(
    desk: Any, approvals: Any, sqlite_db: Database, clock: FakeClock
) -> None:
    _, prefs, ids = desk
    service, decision = approvals
    tg = Recorder("telegram")
    svc = make_service(sqlite_db, clock, ids, prefs, {"telegram": tg}, approvals=service)
    await svc.emit(
        TENANT,
        NotificationEvent(EventType.APPROVAL_NEEDED, "Approve XAUUSD buy?", approval_for=decision),
    )
    assert [a.label for a in tg.sent[0].actions] == ["Approve", "Reject"]
    async with sqlite_db.session(TENANT) as s:
        assert len((await s.execute(select(m.ApprovalLinkRow))).scalars().all()) == 2
    no_links = make_service(sqlite_db, clock, ids, prefs, {"telegram": Recorder("telegram")})
    await no_links.emit(
        TENANT, NotificationEvent(EventType.APPROVAL_NEEDED, "Approve?", approval_for=decision)
    )  # no signing secret configured: text only
    _ = timedelta
