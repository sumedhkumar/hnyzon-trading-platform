"""Operational and safety metrics (FR-M12-04, PRD section 9 KPIs) behind one Prometheus registry.

Two kinds of series:

* **Counters/histograms** incremented where things happen (decisions, orders, kill switch, notifications, jobs, supervisor states).
* **Gauges recomputed at scrape time** from the database (journal completeness, calibration error, LLM spend today, open positions,
  kill switch state). Computing them from the source of truth means they cannot drift from what the UI shows.

Safety KPI -> series (see ``deploy/prometheus/alerts.yml``):
orders outside limits = 0 -> ``hnyzon_orders_outside_limits_total``; kill-switch success 100% -> ``hnyzon_kill_switch_total{result}``;
mismatches resolved < 5 min -> ``hnyzon_reconciliation_clean`` + ``hnyzon_reconciliation_last_clean_timestamp_seconds``;
complete reasoning >= 95% -> ``hnyzon_journal_complete_ratio``; ECE -> ``hnyzon_calibration_ece``;
LLM cost per judged trigger -> ``hnyzon_llm_spend_usd_today`` / ``hnyzon_decisions_total``; p95 latency -> ``hnyzon_decision_duration_seconds``.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import timedelta

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram
from sqlalchemy import func, select

from app.core.interfaces import Clock
from app.core.logging import get_logger
from app.execution.killswitch_store import KillSwitchStore
from app.llm.accounting import UsageStore
from app.memory.journal_check import check_chains
from app.platform.db.models import CalibrationSnapshotRow, PositionRecord, Strategy
from app.platform.db.session import Database
from app.platform.supervisor import ServiceState, ServiceStatus

log = get_logger(__name__)
DECISION_BUCKETS = (0.5, 1, 2.5, 5, 10, 20, 40, 80, 160)


class OpsMetrics:
    def __init__(self, registry: CollectorRegistry) -> None:
        self.registry = registry
        self.decisions = Counter(
            "hnyzon_decisions_total", "Pipeline runs by result", ["result"], registry=registry
        )
        self.decision_seconds = Histogram(
            "hnyzon_decision_duration_seconds",
            "Trigger-to-journal latency",
            buckets=DECISION_BUCKETS,
            registry=registry,
        )
        self.orders = Counter(
            "hnyzon_orders_total", "Executor outcomes", ["status"], registry=registry
        )
        self.orders_outside_limits = Counter(
            "hnyzon_orders_outside_limits_total",
            "Orders that reached a venue without an approving risk decision (must be 0)",
            registry=registry,
        )
        self.kill_switch = Counter(
            "hnyzon_kill_switch_total", "Kill switch events", ["result"], registry=registry
        )
        self.notifications = Counter(
            "hnyzon_notifications_total",
            "Notification deliveries",
            ["channel", "status"],
            registry=registry,
        )
        self.job_runs = Counter(
            "hnyzon_job_runs_total", "Scheduled job runs", ["job", "status"], registry=registry
        )
        self.service_state = Gauge(
            "hnyzon_service_state",
            "1 for the current state of each supervised service",
            ["name", "state"],
            registry=registry,
        )
        self.reconciliation_clean = Gauge(
            "hnyzon_reconciliation_clean",
            "1 when the last reconciliation found no alert-level mismatch",
            registry=registry,
        )
        self.reconciliation_last_clean = Gauge(
            "hnyzon_reconciliation_last_clean_timestamp_seconds",
            "Unix time of the last clean reconciliation",
            registry=registry,
        )
        self.journal_complete = Gauge(
            "hnyzon_journal_complete_ratio",
            "Share of the last 7 days' decisions with a complete reason chain",
            registry=registry,
        )
        self.calibration_ece = Gauge(
            "hnyzon_calibration_ece",
            "Latest expected calibration error",
            ["strategy"],
            registry=registry,
        )
        self.llm_spend = Gauge(
            "hnyzon_llm_spend_usd_today",
            "Priced LLM spend today (unpriced calls excluded)",
            registry=registry,
        )
        self.kill_switch_engaged = Gauge(
            "hnyzon_kill_switch_engaged",
            "1 while the tenant kill switch is engaged",
            registry=registry,
        )
        self.open_positions = Gauge(
            "hnyzon_open_positions",
            "Open positions by environment",
            ["environment"],
            registry=registry,
        )

    # ---- event hooks ----------------------------------------------------------------------------
    def record_service(self, status: ServiceStatus) -> None:
        for state in ServiceState:
            self.service_state.labels(status.name, state.value).set(
                1 if state is status.state else 0
            )

    def record_reconciliation(self, clean: bool, now_ts: float) -> None:
        self.reconciliation_clean.set(1 if clean else 0)
        if clean:
            self.reconciliation_last_clean.set(now_ts)

    # ---- scrape-time gauges ---------------------------------------------------------------------
    async def refresh(
        self,
        db: Database,
        clock: Clock,
        tenants: Sequence[uuid.UUID],
        *,
        usage: UsageStore | None = None,
        kill_switch: KillSwitchStore | None = None,
    ) -> None:
        for tenant in tenants:
            try:
                await self._refresh_tenant(db, clock, tenant, usage, kill_switch)
            except Exception as exc:  # a broken gauge must not break the scrape
                log.error("metrics_refresh_failed", exc_type=type(exc).__name__)

    async def _refresh_tenant(
        self,
        db: Database,
        clock: Clock,
        tenant: uuid.UUID,
        usage: UsageStore | None,
        kill_switch: KillSwitchStore | None,
    ) -> None:
        week = await check_chains(db, tenant, clock.now() - timedelta(days=7))
        self.journal_complete.set(week.complete / week.total if week.total else 1.0)
        async with db.session(tenant) as s:
            names = {
                r.id: r.name for r in (await s.execute(select(Strategy.id, Strategy.name))).all()
            }
            latest = {}
            for row in (
                await s.execute(
                    select(CalibrationSnapshotRow).order_by(CalibrationSnapshotRow.computed_at)
                )
            ).scalars():
                latest[row.strategy_id] = row
            counts = (
                await s.execute(
                    select(PositionRecord.environment, func.count())
                    .where(PositionRecord.status != "closed")
                    .group_by(PositionRecord.environment)
                )
            ).all()
        for strategy_id, row in latest.items():
            if row.ece is not None:
                self.calibration_ece.labels(names.get(strategy_id, str(strategy_id))).set(
                    float(row.ece)
                )
        for env in ("PAPER", "DEMO", "LIVE"):
            self.open_positions.labels(env).set(0)
        for env, n in counts:
            self.open_positions.labels(env).set(n)
        if usage is not None:
            self.llm_spend.set(float((await usage.day_cost(tenant)).priced_cost_usd))
        if kill_switch is not None:
            self.kill_switch_engaged.set(
                1 if (await kill_switch.effective(tenant, None)).engaged else 0
            )
