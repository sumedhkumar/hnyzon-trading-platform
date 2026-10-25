"""OpenTelemetry tracing. A no-op unless enabled; OTLP/HTTP export when an endpoint is configured.

The provider is kept module-local (never installed as the process-global provider) so tests and
embedding applications stay isolated. Spans carry the request correlation id for log/trace joins.
"""

from __future__ import annotations

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter

_provider: TracerProvider | None = None


def setup_tracing(
    enabled: bool,
    *,
    service_name: str = "hnyzon",
    endpoint: str | None = None,
    exporter: SpanExporter | None = None,
) -> TracerProvider | None:
    """Idempotent. ``exporter`` wins over ``endpoint`` (used by tests); with neither, spans are
    created (so ids propagate in logs) but not exported."""
    global _provider
    if not enabled:
        return None
    if _provider is not None:
        return _provider
    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    if exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    elif endpoint:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint)))
    _provider = provider
    return provider


def shutdown_tracing() -> None:
    """Flush and drop the provider (graceful shutdown; also resets state for tests)."""
    global _provider
    if _provider is not None:
        _provider.shutdown()
        _provider = None


def get_tracer(name: str = "hnyzon") -> trace.Tracer:
    if _provider is not None:
        return _provider.get_tracer(name)
    return trace.NoOpTracer()
