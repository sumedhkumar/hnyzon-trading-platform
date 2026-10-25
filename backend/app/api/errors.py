"""Uniform error model: {error: {code, message, correlation_id}}; never a stack trace."""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.errors import (
    AppendOnlyViolationError,
    ConfigError,
    HnyzonError,
    TenantContextError,
    UnknownInstrumentError,
)
from app.core.logging import correlation_id_var, get_logger

log = get_logger(__name__)

API_PREFIXES = ("/api/", "/health", "/ready", "/metrics", "/openapi.json", "/docs")
_STATUS: dict[type[HnyzonError], int] = {
    UnknownInstrumentError: 422,
    TenantContextError: 401,
    AppendOnlyViolationError: 409,
    ConfigError: 500,
}


def error_body(code: str, message: str, **extra: object) -> dict[str, object]:
    return {
        "error": {
            "code": code,
            "message": message,
            "correlation_id": correlation_id_var.get(),
            **extra,
        }
    }


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(HnyzonError)
    async def _domain(_: Request, exc: HnyzonError) -> JSONResponse:
        status = _STATUS.get(type(exc)) or int(getattr(exc, "status", 400))
        extra = {"missing_input": exc.missing_input} if exc.missing_input else {}
        return JSONResponse(error_body(exc.code, exc.message, **extra), status_code=status)

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        fields = [".".join(str(p) for p in e["loc"]) for e in exc.errors()]
        return JSONResponse(
            error_body("validation_error", "request validation failed", fields=fields),
            status_code=422,
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> Response:
        dist = getattr(request.app.state, "dashboard", None)
        if (
            exc.status_code == 404
            and dist is not None
            and request.method == "GET"
            and not request.url.path.startswith(API_PREFIXES)
        ):
            candidate = (dist / request.url.path.lstrip("/")).resolve()
            if (
                request.url.path != "/"
                and candidate.is_file()
                and dist.resolve() in candidate.parents
            ):
                return FileResponse(candidate)
            return FileResponse(
                dist / "index.html", headers={"Cache-Control": "no-cache"}
            )  # the single-page app routes on the client
        return JSONResponse(
            error_body(f"http_{exc.status_code}", str(exc.detail)),
            status_code=exc.status_code,
            headers=exc.headers,  # e.g. Retry-After on a 429
        )

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception) -> JSONResponse:
        log.error("unhandled_exception", exc_type=type(exc).__name__)
        return JSONResponse(error_body("internal_error", "internal server error"), status_code=500)
