"""Gap closure: OpenTelemetry enabled path, OTLP exporter wiring, and the background worker."""

from __future__ import annotations

import asyncio
import io
import json
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import worker
from app.api.main import create_app
from app.core import telemetry
from app.core.config import load_settings
from app.core.logging import configure_logging
from app.platform.db.session import Database


@pytest.fixture(autouse=True)
def _reset_tracing() -> Iterator[None]:
    telemetry.shutdown_tracing()
    yield
    telemetry.shutdown_tracing()


def test_disabled_tracing_is_a_noop() -> None:
    assert telemetry.setup_tracing(False) is None
    with telemetry.get_tracer().start_as_current_span("x") as span:
        assert not span.is_recording()


def test_enabled_tracing_exports_spans_and_is_idempotent() -> None:
    exporter = InMemorySpanExporter()
    provider = telemetry.setup_tracing(True, service_name="svc", exporter=exporter)
    assert provider is not None
    assert telemetry.setup_tracing(True, exporter=InMemorySpanExporter()) is provider
    with telemetry.get_tracer().start_as_current_span("unit") as span:
        span.set_attribute("k", "v")
    (finished,) = exporter.get_finished_spans()
    assert finished.name == "unit" and finished.attributes == {"k": "v"}
    assert finished.resource.attributes["service.name"] == "svc"


def test_endpoint_configures_otlp_http_exporter() -> None:
    provider = telemetry.setup_tracing(True, endpoint="http://127.0.0.1:1/v1/traces")
    assert provider is not None
    processors = provider._active_span_processor._span_processors
    assert any(
        type(p.span_exporter).__name__ == "OTLPSpanExporter"  # type: ignore[attr-defined]
        for p in processors
    )


def test_tracing_without_exporter_still_creates_spans() -> None:
    telemetry.setup_tracing(True)
    with telemetry.get_tracer().start_as_current_span("local") as span:
        assert span.is_recording()


@pytest.fixture
async def traced_app(sqlite_db: Database) -> AsyncIterator[tuple[object, InMemorySpanExporter]]:
    exporter = InMemorySpanExporter()
    provider = telemetry.setup_tracing(True, exporter=exporter)
    assert provider is not None
    app = create_app(load_settings(otel_enabled=True), db=sqlite_db)
    async with app.router.lifespan_context(app):
        yield app, exporter


async def test_request_span_carries_correlation_id(
    traced_app: tuple[object, InMemorySpanExporter],
) -> None:
    app, exporter = traced_app
    transport = httpx.ASGITransport(app=app)  # type: ignore[arg-type]
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        await c.get("/health", headers={"X-Request-ID": "trace1"})
    spans = [s for s in exporter.get_finished_spans() if s.name == "http.request"]
    assert spans and spans[0].attributes is not None
    assert spans[0].attributes["correlation_id"] == "trace1"
    assert spans[0].attributes["http.status_code"] == 200


async def test_worker_heartbeats_touch_alive_file_and_stop_cleanly(tmp_path: Path) -> None:
    buf = io.StringIO()
    alive = tmp_path / "alive"
    stop = asyncio.Event()

    async def drive() -> None:
        await asyncio.sleep(0.15)
        stop.set()

    # run() reconfigures logging, so point it at our buffer afterwards via the same stream
    task = asyncio.create_task(worker.run(0.03, stop=stop, alive_file=alive))
    await asyncio.sleep(0.01)
    configure_logging("INFO", stream=buf)
    await drive()
    await asyncio.wait_for(task, timeout=2)
    assert alive.exists()
    events = [json.loads(line)["event"] for line in buf.getvalue().splitlines() if line.strip()]
    assert "worker_heartbeat" in events and events[-1] == "worker_stopped"


async def test_worker_exits_immediately_when_already_stopped(tmp_path: Path) -> None:
    stop = asyncio.Event()
    stop.set()
    await asyncio.wait_for(worker.run(60, stop=stop, alive_file=tmp_path / "a"), timeout=2)
    assert (tmp_path / "a").exists()
