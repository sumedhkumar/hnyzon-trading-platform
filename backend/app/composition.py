"""The composition root: every service the running application needs, wired once (Module 7).

``build_stack`` is used by the production app factory and by tests (which inject fakes: clock, LLM, data provider, vault). Nothing
else constructs the pipeline, executor or schedulers, so what runs in production is exactly what the tests exercised.

Layering reminder: the LLM/agent/skill/rule packages cannot import the risk engine or executor (import contracts). This module sits
above all of them - it is the one place where a decision pipeline is connected to an executor.
"""

from __future__ import annotations

import re

import asyncio
import contextlib
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.agents.prompts import PromptRegistry
from app.api.hub import EventHub
from app.api.metrics import Metrics
from app.backtest.promotion import PromotionPolicy, StrategyLifecycle
from app.brokers.factory import BrokerFactory, account_key, default_factory, vault_refs
from app.brokers.paper import PaperBroker, PaperConfig
from app.brokers.registry import BrokerHandle, BrokerRegistry
from app.core.clock import SystemClock, UuidGenerator
from app.core.config import Settings
from app.core.enums import Environment, StrategyState, Venue
from app.core.instruments import InstrumentMaster
from app.core.interfaces import (
    Clock,
    IdGenerator,
    KeyVault,
    LLMProvider,
    MarketDataProvider,
    Notifier,
)
from app.core.logging import get_logger
from app.core.models import TriggerEvent
from app.core.models.ops import Notification
from app.data.calendar import CalendarService, StaticCalendar, WeeklyJsonCalendar
from app.data.market_context import MarketContext
from app.data.market_hours import HolidayCalendar, MarketHours
from app.data.news import (
    NewsProvider,
    RssNews,
    StaticNewsProvider,
    default_news_provider,
    load_feeds,
)
from app.data.providers.demo import DemoProvider
from app.data.providers.registry import ProviderRegistry
from app.data.sentiment import FinbertScorer
from app.data.snapshot import SnapshotBuilder
from app.data.tradingview import SwitchableChartBridge
from app.execution.executor import Executor
from app.execution.killswitch_store import KillSwitchStore
from app.execution.outcomes import OutcomeRecorder
from app.execution.position_manager import PositionManager
from app.execution.reconciler import Mismatch, Reconciler
from app.execution.squareoff import SquareOffService
from app.execution.store import ExecutionStore
from app.execution.supervisor import ExecutionSupervisor
from app.llm.accounting import UsageStore
from app.llm.factory import build_llm
from app.llm.pricing import PriceTable
from app.memory.analytics import AnalyticsService
from app.memory.calibration import CalibrationService
from app.memory.kpi import KpiService
from app.memory.outcome_sync import OutcomeSync
from app.memory.recall import TradeMemory
from app.memory.review import WeeklyReviewService
from app.notifications.approvals import ApprovalService
from app.notifications.email import EmailNotifier
from app.notifications.events import EventType, NotificationEvent
from app.notifications.service import NotificationService, PrefsStore
from app.notifications.telegram import TelegramNotifier
from app.notifications.webpush import PushSubscription, WebPushNotifier
from app.pipeline.archive import ContextArchive, FileArchive
from app.pipeline.baseline import BaselineResolver
from app.pipeline.journal import DecisionJournal, JournalEntry
from app.pipeline.orchestrator import DecisionPipeline, PipelineDeps, ProgressEvent
from app.pipeline.risk_inputs import CalibrationSource, RiskInputsAssembler
from app.pipeline.track_record import DbTrackRecord
from app.platform import audit, backup, tradingview_setup
from app.platform.auth import AuthProvider, LocalAuth
from app.platform.auth_factory import build_auth
from app.platform.billing import BillingProvider, RazorpayBilling, StripeBilling
from app.platform.compliance import ComplianceService, region_policy
from app.platform.db.models import BrokerAccount, PushSubscriptionRow, Strategy, Tenant
from app.platform.db.session import Database
from app.platform.equity import EquityStore
from app.platform.impersonation import ImpersonationService
from app.platform.jobs import JobScheduler, JobSpec
from app.platform.kv import InMemoryKV, KeyValueStore, RedisKV
from app.platform.live_gate import PlatformLiveGate
from app.platform.ops_metrics import OpsMetrics
from app.platform.privacy import PrivacyService
from app.platform.quotas import QuotaService, load_plans
from app.platform.risk_limits import RiskLimitsRepository
from app.platform.supervisor import ServiceStatus, Supervisor
from app.platform.vault_factory import build_vault
from app.rules.isolation import build_sandbox
from app.rules.repository import RuleRepository
from app.rules.runner import RuleRunner
from app.skills.proposals import SkillProposalService
from app.skills.repository import SkillRepository
from app.triggers.dispatcher import ProcessResult
from app.triggers.runtime import TriggerRuntime, build_runtime

log = get_logger(__name__)
PAPER_KEY = "paper"
ALL_VENUES = (Venue.MT5, Venue.DHAN, Venue.BYBIT, Venue.PAPER, Venue.YFINANCE)
Notify = Callable[[uuid.UUID, NotificationEvent], Awaitable[None]]


@dataclass
class Stack:
    settings: Settings
    db: Database
    clock: Clock
    ids: IdGenerator
    vault: KeyVault
    kv: KeyValueStore
    master: InstrumentMaster
    hours: MarketHours
    hub: EventHub
    metrics: Metrics
    ops: OpsMetrics
    prices: PriceTable
    usage: UsageStore
    llm: LLMProvider
    providers: ProviderRegistry
    brokers: BrokerRegistry
    skills: SkillRepository
    proposals: SkillProposalService
    rules: RuleRepository
    limits: RiskLimitsRepository
    kill_switch: KillSwitchStore
    exec_store: ExecutionStore
    equity: EquityStore
    calibration: CalibrationService
    analytics: AnalyticsService
    kpi: KpiService
    memory: TradeMemory
    executor: Executor
    reconciler: Reconciler
    outcomes: OutcomeRecorder
    outcome_sync: OutcomeSync
    baselines: BaselineResolver
    review: WeeklyReviewService
    lifecycle: StrategyLifecycle
    pipeline: DecisionPipeline
    runtime: TriggerRuntime
    rule_runner: RuleRunner
    prefs: PrefsStore
    notifications: NotificationService
    approvals: ApprovalService | None
    supervisor: Supervisor
    scheduler: JobScheduler
    exec_supervisor: ExecutionSupervisor
    archive: ContextArchive
    paper: PaperBroker
    notify: Notify
    broker_factory: BrokerFactory
    auth: AuthProvider
    local_auth: LocalAuth | None
    compliance: ComplianceService
    quotas: QuotaService
    privacy: PrivacyService
    live_gate: PlatformLiveGate
    billing: dict[str, BillingProvider]
    impersonation: ImpersonationService | None
    chart: SwitchableChartBridge = field(default_factory=SwitchableChartBridge)
    calendar: CalendarService | None = None  # News calendar tab and Overview ticker (display only)
    market_context: MarketContext | None = None

    async def tenants(self) -> list[uuid.UUID]:
        if self.settings.single_tenant:
            from app.platform.bootstrap import default_tenant_id

            return [default_tenant_id(self.settings.default_tenant_name)]
        async with self.db.admin_session() as s:
            return list((await s.execute(select(Tenant.id))).scalars())

    def snapshot_builder(self, venue: Any) -> SnapshotBuilder:
        v = venue if isinstance(venue, Venue) else Venue(str(venue))
        return SnapshotBuilder(
            self.providers.get(v), self.clock, self.hours, venue=v, master=self.master,
            stale_after_seconds=self.settings.data_stale_after_seconds,
        )  # fmt: skip

    # ---- lifecycle -----------------------------------------------------------------------------
    async def start(self) -> None:
        """Boot sequence: honour ``start_kill_switch_engaged`` BEFORE anything can trade, then start the supervised services."""
        for tenant in await self.tenants():
            if self.settings.start_kill_switch_engaged:
                await self.kill_switch.engage(
                    tenant,
                    reason="started with HNYZON_START_KILL_SWITCH_ENGAGED",
                    actor="system:boot",
                )
        await self.restore_brokers()
        await tradingview_setup.restore(
            self.chart, self.clock, self.vault, self.settings.tradingview_bridge_dir
        )
        if not self.settings.supervisors_enabled:
            return
        if self.settings.embedded_dispatcher:
            self.supervisor.add("triggers", self._trigger_service, critical=True)
            self.supervisor.add("trigger-release", self._release_service)
        self.supervisor.add("execution", self._execution_service, critical=True)
        self.supervisor.add("jobs", self._jobs_service)
        await self.supervisor.start()

    async def restore_brokers(self) -> None:
        """Re-create the adapters of every linked account after a restart (credentials are read from the vault at call time)."""
        for tenant in await self.tenants():
            async with self.db.session(tenant) as s:
                rows = list((await s.execute(select(BrokerAccount))).scalars())
            for row in rows:
                key = account_key(Venue(row.venue), row.id)
                try:
                    venue, env = Venue(row.venue), Environment(row.env.upper())
                    broker = self.broker_factory(venue, env, tenant, vault_refs(venue, row.id))
                    self.brokers.register(
                        BrokerHandle(
                            key, broker, venue, env, row.account_ref_masked or "", row.label
                        )
                    )
                except Exception as exc:  # one bad account must not stop the others, or the app
                    log.error("broker_restore_failed", key=key, exc_type=type(exc).__name__)

    async def stop(self) -> None:
        await self.chart.disconnect()
        await self.supervisor.stop()
        await self.runtime.stop()

    async def _trigger_service(self, stop: asyncio.Event) -> None:
        await self.runtime.dispatcher.recover(await self.tenants())
        await self.runtime.dispatcher.run(stop)

    async def _release_service(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self.runtime.dispatcher.release_due(await self.tenants())
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=30.0)

    async def _execution_service(self, stop: asyncio.Event) -> None:
        interval = float(self.settings.reconcile_interval_seconds)
        while not stop.is_set():
            report = await self.exec_supervisor.tick()
            clean = all(r.clean for r in report.reconcile.values()) and not report.errors
            self.ops.record_reconciliation(clean, self.clock.now().timestamp())
            self.reconciliation_state = {
                "clean": clean,
                "checked_at": self.clock.now().isoformat(),
                "errors": [f"{n}:{e}" for n, _, e in report.errors],
            }
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=interval)

    async def _jobs_service(self, stop: asyncio.Event) -> None:
        await self.scheduler.loop(stop, self.tenants, interval=30.0)

    reconciliation_state: dict[str, Any] | None = None
    backtests: Any = None  # the BacktestService, created on first use (it imports this module)


_STATUS_HEADLINE = {
    "executed": "\u2705 Order placed",
    "judged": "\u23f3 Waiting for your approval",
    "blocked": "\U0001f6ab Not traded",
    "rejected": "\u274c Not traded",
}


def _friendly_reason(reason: str | None) -> str:
    """Turn an internal block reason into a sentence a person can read."""
    text = (reason or "").strip()
    if not text:
        return "The checks did not pass."
    m = re.match(r"pipeline error \((\w+)\)", text)
    if m:
        name = re.sub(r"(?<!^)(?=[A-Z])", " ", m.group(1)).removesuffix(" Error").lower()
        return f"The system hit a problem ({name}), so it stopped before placing anything."
    return text[:1].upper() + text[1:]


def _decision_lines(verdict: Any, block_reason: str | None, status: str) -> tuple[str, ...]:
    """The body of the decision notification: a headline, the why, and a reassurance when nothing was traded."""
    lines = [_STATUS_HEADLINE.get(status, f"Status: {status}")]
    if verdict:
        lines.append(f"Confidence {verdict.confidence}: {verdict.thesis[:200]}")
    else:
        lines.append(f"Why: {_friendly_reason(block_reason)}")
    if status in ("blocked", "rejected"):
        lines.append("No order was sent. Your account is unchanged.")
    return tuple(lines)


def _default_vault(settings: Settings) -> KeyVault:
    return build_vault(settings)


def _data_providers(
    settings: Settings,
    clock: Clock,
    master: InstrumentMaster,
    chart: SwitchableChartBridge | None = None,
) -> ProviderRegistry:
    registry = ProviderRegistry()
    if settings.data_provider in ("mt5", "tradingview"):
        # live candles for the MT5 venue only; every other venue (and the paper broker) keeps the demo path
        for venue in ALL_VENUES:
            if venue is Venue.MT5:
                registry.register(venue, _live_mt5_venue(settings, clock, master, chart))
            else:
                registry.register(
                    venue,
                    DemoProvider(
                        clock, master=master, venue=venue if venue is not Venue.PAPER else Venue.MT5
                    ),
                )
    elif settings.data_provider == "yfinance":
        from app.data.providers.yfinance import YfinanceProvider

        shared: MarketDataProvider = YfinanceProvider(clock, master=master)
        for venue in ALL_VENUES:
            registry.register(venue, shared)
    else:  # "fake": deterministic synthetic data for the demo, tests and offline development
        for venue in ALL_VENUES:
            registry.register(
                venue,
                DemoProvider(
                    clock, master=master, venue=venue if venue is not Venue.PAPER else Venue.MT5
                ),
            )
    return registry


def _live_mt5_venue(
    settings: Settings, clock: Clock, master: InstrumentMaster, chart: SwitchableChartBridge | None
) -> MarketDataProvider:
    if settings.data_provider == "tradingview":
        from app.data.providers.tradingview import TradingViewProvider

        bridge = chart if chart is not None else SwitchableChartBridge()
        return TradingViewProvider(clock, lambda: bridge.client, master=master)
    from app.data.providers.mt5 import Mt5Provider

    return Mt5Provider(clock, master=master, auto_offset=True)


def _hours(settings: Settings) -> MarketHours:
    holidays = (
        HolidayCalendar.from_yaml(Path(settings.nse_holidays_file))
        if settings.nse_holidays_file
        else HolidayCalendar.from_yaml()
    )
    return MarketHours(holidays)


def _news_source(settings: Settings, clock: Clock, master: InstrumentMaster) -> NewsProvider:
    if settings.news_source != "live":
        return StaticNewsProvider(clock, [], master=master)
    feeds = load_feeds(Path(settings.news_feeds_file)) if settings.news_feeds_file else None
    scorer = FinbertScorer() if settings.sentiment_scorer == "finbert" else None
    return default_news_provider(
        clock, finnhub_key=settings.finnhub_api_key, master=master, feeds=feeds, scorer=scorer
    )


def _market_context(settings: Settings, clock: Clock, master: InstrumentMaster) -> MarketContext:
    """The News tabs read the same feeds file as the analysts; offline (empty, labelled) unless news is live."""
    if settings.news_source != "live":
        return MarketContext(clock, None)
    feeds = load_feeds(Path(settings.news_feeds_file)) if settings.news_feeds_file else None
    return MarketContext(clock, RssNews(clock, feeds=feeds, master=master))


def _calendar_source(settings: Settings, clock: Clock) -> Any:
    if settings.calendar_feed_url:
        return WeeklyJsonCalendar(clock, url=settings.calendar_feed_url)
    if settings.news_source == "live":  # live mode includes the free FairEconomy weekly feed
        return WeeklyJsonCalendar(clock)
    return StaticCalendar([])


def _channels(
    settings: Settings,
    vault: KeyVault,
    db: Database,
    tenants: Callable[[], Awaitable[list[uuid.UUID]]],
) -> dict[str, Notifier]:
    channels: dict[str, Notifier] = {}

    async def telegram_token() -> str:
        try:
            return await vault.get_secret("telegram:bot_token")
        except Exception:
            return ""

    if settings.telegram_chat_id:
        channels["telegram"] = TelegramNotifier(telegram_token, settings.telegram_chat_id)
    if settings.smtp_host and settings.smtp_from and settings.notify_email_to:

        async def smtp_password() -> str | None:
            try:
                return await vault.get_secret("smtp:password")
            except Exception:
                return None

        channels["email"] = EmailNotifier(
            settings.smtp_host,
            settings.smtp_port,
            settings.smtp_from,
            settings.notify_email_to,
            username=settings.smtp_user,
            password=smtp_password,
        )

    async def subscriptions() -> list[PushSubscription]:
        out: list[PushSubscription] = []
        for tenant in await tenants():
            async with db.session(tenant) as s:
                out += [
                    PushSubscription(r.endpoint, r.p256dh, r.auth)
                    for r in (await s.execute(select(PushSubscriptionRow))).scalars()
                ]
        return out

    async def vapid() -> str | None:
        try:
            return await vault.get_secret("webpush:vapid_private_key")
        except Exception:
            return None

    channels["webpush"] = _LazyWebPush(subscriptions, vapid)
    return channels


class _LazyWebPush:
    """Web push needs a VAPID key from the vault; resolve it at send time so a later-stored key just works."""

    name = "webpush"

    def __init__(
        self,
        subscriptions: Callable[[], Awaitable[list[PushSubscription]]],
        vapid: Callable[[], Awaitable[str | None]],
    ) -> None:
        self._subscriptions, self._vapid = subscriptions, vapid

    async def send(self, notification: Notification) -> None:
        await WebPushNotifier(self._subscriptions, vapid_private_key=await self._vapid()).send(
            notification
        )


def _spec_for(providers: ProviderRegistry) -> Callable[[str], Awaitable[Any]]:
    async def spec(symbol: str) -> Any:
        return await providers.get(Venue.MT5).instrument_spec(symbol)

    return spec


def _pause_hook(
    pause: Callable[[uuid.UUID, uuid.UUID | None, str], Awaitable[None]],
) -> Callable[[uuid.UUID, uuid.UUID, str], Awaitable[None]]:
    async def hook(tenant_id: uuid.UUID, strategy_id: uuid.UUID, reason: str) -> None:
        await pause(tenant_id, strategy_id, reason)

    return hook


def _job_failed(
    notify: Notify, ops: OpsMetrics
) -> Callable[[uuid.UUID, str, str], Awaitable[None]]:
    async def failed(tenant_id: uuid.UUID, job: str, detail: str) -> None:
        ops.job_runs.labels(job, "failed").inc()
        await notify(
            tenant_id,
            NotificationEvent(
                EventType.JOB_FAILED, f"Scheduled job failed: {job}", (detail,), key=f"job:{job}"
            ),
        )

    return failed


async def _strategies(
    db: Database, tenant_id: uuid.UUID, *, states: tuple[str, ...] = ("paper", "live")
) -> list[Strategy]:
    async with db.session(tenant_id) as s:
        return list((await s.execute(select(Strategy).where(Strategy.state.in_(states)))).scalars())


def _jobs(
    settings: Settings, db: Database, clock: Clock, ref: list[Stack], outcome_sync: OutcomeSync, baselines: BaselineResolver, calibration: CalibrationService,
    review: WeeklyReviewService, rule_runner: RuleRunner, notify: Notify,
) -> list[JobSpec]:  # fmt: skip
    async def sync(tenant: uuid.UUID) -> str:
        r = await outcome_sync.run_once(tenant)
        return f"recorded {r.recorded}, no history {r.no_history}, no risk amount {r.no_risk_amount}, summaries updated {r.memory_updated}"

    async def resolve(tenant: uuid.UUID) -> str:
        return f"resolved {await baselines.resolve_open(tenant)} rules-only trade(s)"

    async def calibrate(tenant: uuid.UUID) -> str:
        done = []
        for s in await _strategies(db, tenant):
            result = await calibration.recompute(tenant, s.id)
            done.append(f"{s.name}: {result.status.value}")
        return "; ".join(done) or "no active strategies"

    async def weekly(tenant: uuid.UUID) -> str:
        lines = []
        for s in await _strategies(db, tenant):
            report = await review.run(tenant, s.id)
            lines.append(
                f"{s.name}: {report.metrics.get('trades', 0)} trades, {len(report.findings)} finding(s)"
                + (", skill change proposed" if report.proposal_id else "")
            )
        if lines:
            await notify(
                tenant,
                NotificationEvent(
                    EventType.WEEKLY_REPORT,
                    "Weekly review is ready",
                    tuple(lines),
                    key=f"weekly:{clock.now().date().isoformat()}",
                ),
            )
        return "; ".join(lines) or "no active strategies"

    async def rules(tenant: uuid.UUID) -> str:
        ran = []
        for s in await _strategies(db, tenant):
            result = await rule_runner.run_strategy(tenant, s.id)
            if result.status != "no_rule":
                ran.append(f"{s.name}: {result.status}")
        return "; ".join(ran) or "no strategy has a rule"

    async def brief(tenant: uuid.UUID) -> str:
        stack = ref[0]
        ks = await stack.kill_switch.effective(tenant, None)
        positions = await stack.exec_store.open_positions(tenant)
        lines = [
            f"Kill switch: {'ENGAGED' if ks.engaged else 'off'}",
            f"Open positions: {len(positions)}",
            f"Environment: {settings.environment.value}",
        ]
        await notify(
            tenant,
            NotificationEvent(
                EventType.SESSION_BRIEF,
                "Session brief",
                tuple(lines),
                key=f"brief:{clock.now().date().isoformat()}",
            ),
        )
        return "; ".join(lines)

    async def backup_job(tenant: uuid.UUID) -> str:
        if not settings.database_url.startswith("sqlite"):
            return "skipped: Postgres backups are taken with pg_dump (see docs/runbook-dr.md)"
        info = await backup.backup(settings.database_url, Path(settings.backup_dir), clock)
        removed = backup.prune(Path(settings.backup_dir), settings.backup_keep)
        return f"{info.path.name} ({info.size} bytes), pruned {len(removed)}"

    async def integrity(tenant: uuid.UUID) -> str:
        async with db.session(tenant) as s:
            result = await audit.AuditLog(s, clock, UuidGenerator()).verify()
        if not result.ok:
            raise RuntimeError(
                f"audit chain broken at seq {result.first_broken_seq}: {result.reason}"
            )
        return f"audit chain intact ({result.checked} entries)"

    async def retention(tenant: uuid.UUID) -> str:
        removed = await ref[0].privacy.run_retention(tenant)
        return "pruned " + (", ".join(f"{n} {k}" for k, n in removed.items() if n) or "nothing")

    return [
        JobSpec("outcome_sync", sync, every=timedelta(minutes=5), description="Record outcomes for positions the platform closed"),
        JobSpec("baselines", resolve, every=timedelta(minutes=5), description="Resolve rules-only counterfactual trades"),
        JobSpec("rules", rules, every=timedelta(minutes=1), timeout=120.0, description="Evaluate strategy rules on bar close"),
        JobSpec("calibration", calibrate, every=timedelta(hours=1), description="Recompute confidence calibration"),
        JobSpec("weekly_review", weekly, daily_at=time(7, 0), weekday=0, timeout=900.0, description="Monday weekly review"),
        JobSpec("session_brief", brief, daily_at=time(6, 30), description="Daily session brief"),
        JobSpec("integrity", integrity, daily_at=time(3, 0), description="Verify the audit hash chain"),
        JobSpec("retention", retention, daily_at=time(3, 30), description="Prune operational rows past their retention period"),
        JobSpec("backup", backup_job, daily_at=time(2, 0), timeout=900.0, description="Database backup"),
    ]  # fmt: skip


def build_stack(
    settings: Settings,
    db: Database,
    *,
    clock: Clock | None = None,
    ids: IdGenerator | None = None,
    vault: KeyVault | None = None,
    redis: Any | None = None,
    kv: KeyValueStore | None = None,
    llm: LLMProvider | None = None,
    providers: ProviderRegistry | None = None,
    news: NewsProvider | None = None,
    metrics: Metrics | None = None,
    archive: ContextArchive | None = None,
    broker_factory: BrokerFactory | None = None,
    calibration_override: CalibrationSource | None = None,
) -> Stack:
    clock = clock or SystemClock()
    ids = ids or UuidGenerator()
    vault = vault or _default_vault(settings)
    kv = kv or (RedisKV(redis) if redis is not None else InMemoryKV(clock))
    master = InstrumentMaster.from_yaml()
    metrics = metrics or Metrics()
    ops = OpsMetrics(metrics.registry)
    hub = EventHub()
    prices = PriceTable()
    usage = UsageStore(db, clock, ids)
    llm = llm or build_llm(settings, vault, prices)
    chart = SwitchableChartBridge()  # shared: the pipeline's chart context and the tradingview data source
    providers = providers or _data_providers(settings, clock, master, chart)
    brokers = BrokerRegistry()
    paper = PaperBroker(
        clock,
        providers.get(Venue.PAPER),
        master,
        config=PaperConfig(starting_balance=settings.paper_starting_balance),
    )
    brokers.register(
        BrokerHandle(
            PAPER_KEY,
            paper,
            Venue.PAPER,
            Environment.PAPER,
            paper.config.account_ref,
            "Paper account",
        )
    )

    # ---- platform: accounts, compliance, plans, privacy ---------------------------------------
    auth, local_auth = build_auth(settings, db, clock, ids)
    compliance = ComplianceService(
        db, clock, ids, region_policy(settings.region_flags, self_host=settings.single_tenant)
    )
    quotas = QuotaService(
        db, clock, load_plans(Path(settings.plans_file) if settings.plans_file else None)
    )
    live_gate = PlatformLiveGate(compliance, quotas)
    privacy = PrivacyService(
        db,
        clock,
        admin_db=Database(settings.admin_database_url) if settings.admin_database_url else None,
        vault=vault,
        archive_root=Path(settings.archive_dir),
        receipts=Path(settings.erasure_receipts_file),
        retention_days=settings.retention_days,
    )
    billing: dict[str, BillingProvider] = {
        "stripe": StripeBilling(
            settings.stripe_api_key, settings.stripe_webhook_secret, settings.stripe_price_ids
        ),
        "razorpay": RazorpayBilling(
            settings.razorpay_key_id,
            settings.razorpay_key_secret,
            settings.razorpay_webhook_secret,
            settings.razorpay_plan_ids,
        ),
    }
    impersonation = ImpersonationService(db, clock, ids, local_auth) if local_auth else None

    skills = SkillRepository(db, clock, ids)
    proposals = SkillProposalService(db, skills, clock, ids)
    rules = RuleRepository(db, clock, ids)
    limits = RiskLimitsRepository(db, clock, ids)
    kill_switch = KillSwitchStore(db, clock, ids)
    exec_store = ExecutionStore(db, clock, ids)
    equity = EquityStore(db, clock, ids)
    track = DbTrackRecord(db)
    calibration = CalibrationService(db, clock, ids)
    analytics = AnalyticsService(db)
    kpi = KpiService(db, clock, analytics)
    memory = TradeMemory(db)
    executor = Executor(exec_store, brokers, kill_switch, settings, clock, ids, live_gate=live_gate)
    outcomes = OutcomeRecorder(db, clock, ids)
    ref: list[Stack] = []

    async def tenants() -> list[uuid.UUID]:
        return await ref[0].tenants()

    # ---- notifications ------------------------------------------------------------------------
    approvals = (
        ApprovalService(db, clock, ids, settings.secret_key, base_url=settings.public_base_url)
        if settings.secret_key is not None
        else None
    )
    prefs = PrefsStore(db, clock, ids)
    notifications = NotificationService(
        db, clock, ids, prefs, _channels(settings, vault, db, tenants), kv=kv, approvals=approvals
    )

    async def notify(tenant_id: uuid.UUID, event: NotificationEvent) -> None:
        report = await notifications.emit(tenant_id, event)
        for channel in report.sent:
            ops.notifications.labels(channel, "ok").inc()
        for channel in report.failed:
            ops.notifications.labels(channel, "failed").inc()
        hub.publish(
            tenant_id,
            "notification",
            {
                "event": event.type.value,
                "title": event.title,
                "sent": report.sent,
                "failed": sorted(report.failed),
                "skipped": report.skipped,
            },
        )

    lifecycle = StrategyLifecycle(
        db, clock, ids, analytics, calibration, PromotionPolicy(), live_gate=live_gate
    )

    async def alert_mismatch(m: Mismatch) -> None:
        for tenant_id in await tenants():
            await notify(
                tenant_id,
                NotificationEvent(
                    EventType.RECONCILIATION_MISMATCH,
                    f"Reconciliation: {m.kind}",
                    (m.detail,),
                    key=f"{m.kind}:{m.detail}"[:120],
                ),
            )

    async def pause_strategy(
        tenant_id: uuid.UUID, strategy_id: uuid.UUID | None, reason: str
    ) -> None:
        if strategy_id is None:
            return
        await lifecycle.transition(
            tenant_id, strategy_id, StrategyState.PAUSED, actor="system:risk"
        )
        hub.publish(tenant_id, "decision", {"paused_strategy": str(strategy_id), "reason": reason})
        await notify(
            tenant_id,
            NotificationEvent(
                EventType.DAILY_LOSS,
                "Strategy paused by the risk engine",
                (reason,),
                key=f"pause:{strategy_id}",
            ),
        )

    reconciler = Reconciler(
        exec_store, brokers, executor, outcomes, clock, alert=alert_mismatch, pause=pause_strategy
    )

    # ---- decision pipeline -------------------------------------------------------------------
    assembler = RiskInputsAssembler(
        db, clock, brokers, limits, kill_switch, equity, track, calibration_override or calibration
    )
    news_provider = news or _news_source(settings, clock, master)
    calendar = CalendarService(_calendar_source(settings, clock), clock)

    async def progress(event: ProgressEvent) -> None:
        hub.publish(
            event.tenant_id,
            "progress",
            {
                "trigger_id": str(event.trigger_id),
                "run_id": event.run_id,
                "stage": event.stage,
                "detail": event.detail,
            },
        )

    resolved_archive: ContextArchive = archive or FileArchive(Path(settings.archive_dir))

    async def announce(event: TriggerEvent, entry: JournalEntry, result: ProcessResult) -> None:
        """Turn a finished run into the dashboard refresh and the notifications people asked for."""
        verdict, risk = entry.verdict, entry.risk
        title_core = f"{event.instrument} {verdict.direction.value if verdict and verdict.direction else (event.direction.value if event.direction else 'setup')}"
        hub.publish(
            event.tenant_id,
            "decision",
            {
                "decision_id": str(entry.decision_id),
                "status": result.status,
                "instrument": event.instrument,
            },
        )
        ops.decisions.labels(result.status).inc()
        base = (
            (f"Confidence {verdict.confidence}: {verdict.thesis[:200]}",)
            if verdict
            else ((entry.block_reason or "blocked"),)
        )
        await notify(
            event.tenant_id,
            NotificationEvent(
                EventType.NEW_DECISION,
                f"Decision: {title_core}",
                _decision_lines(verdict, entry.block_reason, result.status),
            ),
        )
        if result.status == "executed" and risk is not None:
            await notify(
                event.tenant_id,
                NotificationEvent(
                    EventType.ORDER_RESULT,
                    f"Order placed: {title_core}",
                    (f"Stop {risk.sl}, target {risk.tp}",),
                    amounts=(("Risk", risk.risk_amount or Decimal(0)),),
                ),
            )
        elif (
            result.status == "judged"
            and "manual confirmation" in (result.reason or "")
            and risk is not None
        ):
            await notify(
                event.tenant_id,
                NotificationEvent(
                    EventType.APPROVAL_NEEDED,
                    f"Approve {title_core}?",
                    (*base, f"Size {risk.size}, stop {risk.sl}, target {risk.tp}"),
                    amounts=(("Risk", risk.risk_amount or Decimal(0)),),
                    approval_for=entry.decision_id,
                    key=f"approve:{entry.decision_id}",
                ),
            )
        elif risk is not None and risk.action.value == "veto":
            vetoes = [r.detail for r in risk.reasons if r.outcome == "veto"][:3]
            await notify(
                event.tenant_id,
                NotificationEvent(
                    EventType.RISK_VETO, f"Risk engine vetoed {title_core}", tuple(vetoes)
                ),
            )

    deps = PipelineDeps(
        db=db, clock=clock, ids=ids, llm=llm, prices=prices, usage=usage, prompts=PromptRegistry(), skills=skills,
        journal=DecisionJournal(db, clock, ids), track=track, snapshot_builder=lambda venue: ref[0].snapshot_builder(venue), master=master,
        news=news_provider, calendar=calendar, memory=memory, risk_inputs=assembler, executor=executor,
        archive=resolved_archive, progress=progress, on_pause=_pause_hook(pause_strategy), on_result=announce,
        context_budget_tokens=settings.context_token_budget, chart=chart,
    )  # fmt: skip
    pipeline = DecisionPipeline(deps)
    runtime = build_runtime(
        settings,
        db,
        metrics.registry,
        redis=redis,
        clock=clock,
        ids=ids,
        processor=pipeline,
        vault=vault,
        kv=kv,
        plan_guard=quotas.ai_stop_reason,
    )

    # ---- memory, review, rules -----------------------------------------------------------------
    outcome_sync = OutcomeSync(db, brokers, outcomes)
    baselines = BaselineResolver(db, clock, providers.get(Venue.MT5), _spec_for(providers))
    review = WeeklyReviewService(
        db, clock, ids, analytics, skills, proposals, provider=providers.get(Venue.MT5), llm=llm
    )
    rule_runner = RuleRunner(
        db,
        rules,
        build_sandbox(settings),
        lambda venue: ref[0].snapshot_builder(venue),
        runtime.ingestor,
        kv,
    )

    # ---- supervisors and scheduled jobs --------------------------------------------------------
    square_off = SquareOffService(exec_store, executor, brokers, clock)
    manager = PositionManager(exec_store, executor, brokers, clock)
    exec_supervisor = ExecutionSupervisor(
        tenants,
        reconciler,
        square_off,
        manager,
        interval_seconds=float(settings.reconcile_interval_seconds),
    )

    async def on_service(status: ServiceStatus) -> None:
        ops.record_service(status)
        for tenant_id in await tenants():
            hub.publish(
                tenant_id,
                "service",
                {"name": status.name, "state": status.state.value, "detail": status.describe()},
            )
            if status.state.value in ("failed", "restarting"):
                await notify(
                    tenant_id,
                    NotificationEvent(
                        EventType.SERVICE_STATE,
                        f"Service {status.name}: {status.state.value}",
                        (status.describe(),),
                        key=f"svc:{status.name}:{status.state.value}",
                    ),
                )

    supervisor = Supervisor(clock, on_change=on_service)
    scheduler = JobScheduler(
        db, clock, ids, kv, _jobs(settings, db, clock, ref, outcome_sync, baselines, calibration, review, rule_runner, notify), on_failure=_job_failed(notify, ops)
    )  # fmt: skip

    stack = Stack(
        settings=settings, db=db, clock=clock, ids=ids, vault=vault, kv=kv, master=master, hours=_hours(settings), hub=hub, metrics=metrics, ops=ops, prices=prices, usage=usage,
        llm=llm, providers=providers, brokers=brokers, skills=skills, proposals=proposals, rules=rules, limits=limits, kill_switch=kill_switch, exec_store=exec_store,
        equity=equity, calibration=calibration, analytics=analytics, kpi=kpi, memory=memory, executor=executor, reconciler=reconciler, outcomes=outcomes, outcome_sync=outcome_sync,
        baselines=baselines, review=review, lifecycle=lifecycle, pipeline=pipeline, runtime=runtime, rule_runner=rule_runner, prefs=prefs, notifications=notifications,
        approvals=approvals, supervisor=supervisor, scheduler=scheduler, exec_supervisor=exec_supervisor, archive=deps.archive, paper=paper, notify=notify,
        broker_factory=broker_factory or default_factory(clock, vault, master, mt5_terminal_path=settings.mt5_terminal_path), auth=auth, local_auth=local_auth, compliance=compliance, quotas=quotas,
        privacy=privacy, live_gate=live_gate, billing=billing, impersonation=impersonation, chart=chart,
        calendar=calendar, market_context=_market_context(settings, clock, master),
    )  # fmt: skip
    ref.append(stack)
    return stack
