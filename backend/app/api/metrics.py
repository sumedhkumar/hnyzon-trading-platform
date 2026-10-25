"""Prometheus metrics (FR-M12-04). One registry per app instance (test-friendly)."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.requests = Counter(
            "hnyzon_http_requests_total",
            "HTTP requests",
            ["method", "route", "status"],
            registry=self.registry,
        )
        self.latency = Histogram(
            "hnyzon_http_request_seconds",
            "HTTP latency",
            ["method", "route"],
            registry=self.registry,
        )
        self.errors = Counter(
            "hnyzon_unhandled_errors_total", "Unhandled exceptions", registry=self.registry
        )

    def render(self) -> bytes:
        return generate_latest(self.registry)
