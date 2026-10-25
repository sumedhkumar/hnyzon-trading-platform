"""Prometheus counters for the data layer and trigger pipeline (FR-M12-04)."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter


class TriggerMetrics:
    def __init__(self, registry: CollectorRegistry) -> None:
        self.ingested = Counter(
            "hnyzon_trigger_ingest_total", "Trigger ingest outcomes", ["outcome"], registry=registry
        )
        self.status = Counter(
            "hnyzon_trigger_status_total",
            "Trigger status transitions",
            ["status"],
            registry=registry,
        )
        self.rate_limited = Counter(
            "hnyzon_webhook_rate_limited_total",
            "Webhooks rejected by rate limiting",
            ["scope"],
            registry=registry,
        )
        self.auth_failures = Counter(
            "hnyzon_webhook_auth_failures_total",
            "Webhook authentication failures",
            ["reason"],
            registry=registry,
        )
        self.data_events = Counter(
            "hnyzon_data_events_total", "Data-layer resilience events (hit, miss, retry, failure, "
            "stale_served, breaker_open)", ["source", "event"], registry=registry,
        )  # fmt: skip

    def data_observer(self, source: str, event: str) -> None:
        """Pass as ``observer=`` to ResilientCall so provider failures are visible."""
        self.data_events.labels(source, event).inc()
