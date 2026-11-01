"""FastAPI app factory (FR-M12-04, FR-M11-12)."""

from __future__ import annotations

import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from fastapi import Depends, FastAPI, Request, Response

from app.api import (
    account,
    analytics,
    decisions,
    governance,
    health,
    live,
    market_context,
    research,
    settings_api,
    setup_api,
    strategies,
    trading,
    triggers,
    v1,
)
from app.api.errors import install_error_handlers
from app.api.metrics import Metrics
from app.api.security import authorize
from app.core.clock import SystemClock, UuidGenerator
from app.core.config import Settings, load_settings
from app.core.logging import configure_logging, correlation, get_logger
from app.core.telemetry import get_tracer, setup_tracing, shutdown_tracing
from app.platform.auth_factory import build_auth
from app.platform.bootstrap import default_tenant_id, ensure_default_tenant
from app.platform.db.session import Database
from app.triggers.dispatcher import TriggerProcessor
from app.triggers.runtime import TriggerRuntime, build_runtime

if TYPE_CHECKING:
    from app.composition import Stack

log = get_logger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    db: Database | None = None,
    redis: Any | None = None,
    bootstrap: bool = True,
    runtime: TriggerRuntime | None = None,
    processor: TriggerProcessor | None = None,
    run_dispatcher: bool = False,
    stack: Stack | None = None,
    run_background: bool = False,
) -> FastAPI:
    settings = settings or load_settings()
    owns_db = db is None
    database = db or Database(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
    )
    if redis is None and settings.redis_url:
        from redis.asyncio import from_url

        redis = from_url(settings.redis_url)  # type: ignore[no-untyped-call]
    owns_redis = redis is not None and db is None

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level)
        setup_tracing(settings.otel_enabled, endpoint=settings.otel_endpoint)
        if bootstrap and settings.single_tenant:
            await ensure_default_tenant(database, SystemClock(), settings.default_tenant_name)
        log.info("startup", environment=settings.environment.value, auth_mode=settings.auth_mode)
        local = app.state.local_auth
        if local is not None and await local.user_count() == 0:
            # printed, not logged: it is a one-time credential for the operator who can read the process output
            print(
                f"[hnyzon] first run: create the owner account in the dashboard with setup code {app.state.setup_token}",
                file=sys.stderr,
                flush=True,
            )
        if stack is not None and run_background:
            await stack.start()
        elif run_dispatcher:
            tenants = (
                [default_tenant_id(settings.default_tenant_name)] if settings.single_tenant else []
            )
            await app.state.triggers.start(tenants)
        try:
            yield
        finally:  # graceful shutdown
            log.info("shutdown")
            if stack is not None and run_background:
                await stack.stop()
            await app.state.triggers.stop()
            shutdown_tracing()
            if owns_db:
                await database.dispose()
            close = getattr(app.state.redis, "aclose", None)
            if close is not None and owns_redis:
                await close()

    app = FastAPI(
        title="Hnyzon",
        version=v1.API_VERSION,
        lifespan=lifespan,
        dependencies=[Depends(authorize)],
    )
    app.state.settings = settings
    app.state.db = database
    app.state.metrics = Metrics()
    app.state.redis = redis
    app.state.stack = stack
    if stack is not None:
        app.state.metrics = stack.metrics
        app.state.auth, app.state.local_auth = stack.auth, stack.local_auth
    else:
        app.state.auth, app.state.local_auth = build_auth(
            settings, database, SystemClock(), UuidGenerator()
        )
    configured = settings.setup_token.get_secret_value() if settings.setup_token else ""
    app.state.setup_token = (
        configured or account.new_setup_token()
    )  # an empty value must never become "no code needed"
    app.state.triggers = (
        (stack.runtime if stack is not None else None)
        or runtime
        or build_runtime(
            settings, database, app.state.metrics.registry, redis=redis, processor=processor
        )
    )

    @app.middleware("http")
    async def request_context(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        incoming = request.headers.get("x-request-id")
        cid = incoming if incoming and incoming.isalnum() and len(incoming) <= 64 else None
        started = time.perf_counter()
        with (
            correlation(cid) as request_id,
            get_tracer().start_as_current_span("http.request") as span,
        ):
            span.set_attribute("correlation_id", request_id)
            span.set_attribute("http.method", request.method)
            status = 500
            try:
                response = await call_next(request)
                status = response.status_code
                span.set_attribute("http.status_code", status)
            except Exception:
                app.state.metrics.errors.inc()
                raise
            finally:
                route = request.scope.get("route")
                path = getattr(route, "path", "unmatched")
                elapsed = time.perf_counter() - started
                app.state.metrics.requests.labels(request.method, path, str(status)).inc()
                app.state.metrics.latency.labels(request.method, path).observe(elapsed)
                log.info(
                    "request",
                    method=request.method,
                    path=path,
                    status=status,
                    duration_ms=round(elapsed * 1000, 2),
                )
            response.headers["X-Request-ID"] = request_id
            return response

    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(v1.router)
    app.include_router(triggers.router)
    app.include_router(analytics.router)
    for module in (
        decisions,
        trading,
        strategies,
        settings_api,
        setup_api,
        research,
        live,
        market_context,
        account,
        governance,
    ):
        app.include_router(module.router)
    _serve_dashboard(app, settings)
    return app


def _serve_dashboard(app: FastAPI, settings: Settings) -> None:
    """Serve the built dashboard at / (single-container self-host).

    Implemented as the fallback for a 404 on a GET (see ``install_error_handlers``), so every real route - including ones added
    later - always wins over the single-page app.
    """
    from pathlib import Path

    from fastapi.staticfiles import StaticFiles

    if not settings.frontend_dir:
        return
    dist = Path(settings.frontend_dir)
    if not (dist / "index.html").is_file():
        return
    if (dist / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")
    app.state.dashboard = dist


def create_production_app() -> FastAPI:
    """Uvicorn ``--factory`` entry point: settings from the environment, the full composed stack, supervised background services."""
    from app.composition import build_stack

    settings = load_settings()
    if (
        settings.frontend_dir is None
    ):  # production: serve the dashboard built next to the backend, when there is one
        from pathlib import Path

        built = Path(__file__).resolve().parents[3] / "frontend" / "dist"
        if (built / "index.html").is_file():
            settings = settings.model_copy(update={"frontend_dir": str(built)})
    database = Database(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
    )
    redis = None
    if settings.redis_url:
        from redis.asyncio import from_url

        redis = from_url(settings.redis_url)  # type: ignore[no-untyped-call]
    stack = build_stack(settings, database, redis=redis)
    return create_app(
        settings,
        db=database,
        redis=redis,
        stack=stack,
        run_background=settings.embedded_dispatcher or settings.supervisors_enabled,
    )
