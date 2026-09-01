"""FastAPI application factory: middleware chain, error envelope, lifespan.

Middleware order is the first half of the pipeline in API 1.3::

    CORS -> RequestID -> Logging -> [RateLimit -> AuthN -> ... as dependencies]

Starlette runs middleware in reverse registration order, so the registrations
below read bottom-up. They are commented accordingly rather than left as a trap.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.cors import CORSMiddleware

from chase.api.v1.routers import (
    audit_logs,
    customers,
    health,
    integrations,
    invoices,
    me,
    memberships,
    organizations,
    receivables,
    recommendations,
)
from chase.api.v1.webhooks import clerk, quickbooks
from chase.config import Settings, get_settings
from chase.core.errors import AppError, ErrorCode
from chase.core.ids import new_id
from chase.core.logging import (
    bind_request_context,
    clear_request_context,
    configure_logging,
    get_logger,
)
from chase.core.redis import create_redis
from chase.db.session import dispose_engines

log = get_logger(__name__)

API_V1_PREFIX = "/api/v1"

# Routes that legitimately carry no authentication dependency. The test that
# audits every route for one reads this list, so adding an entry is a visible,
# reviewable act rather than an omission nobody notices (SECURITY 5).
PUBLIC_ROUTE_PATHS = frozenset(
    {
        "/health",
        "/ready",
        "/openapi.json",
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
        f"{API_V1_PREFIX}/webhooks/clerk",  # authenticated by Svix signature
        # Authenticated by intuit-signature (HMAC-SHA256 over the raw body).
        f"{API_V1_PREFIX}/webhooks/quickbooks",
        # Reached by a browser redirect from Intuit, which carries no
        # Authorization header. Authenticated by the Redis-bound single-use
        # OAuth state instead -- see the router docstring.
        f"{API_V1_PREFIX}/integrations/accounting/quickbooks/callback",
    }
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Own the connection pools for the process lifetime.

    Redis and httpx clients are created once and shared. Per-request clients
    exhaust file descriptors under load and defeat connection reuse, which for
    the JWKS cache would mean a TCP handshake on the auth path of every request.
    """
    settings = get_settings()
    configure_logging(settings)

    app.state.redis = create_redis(settings.redis_url, health_check_interval=30)
    app.state.http_client = httpx.AsyncClient(timeout=10.0)

    log.info("api.startup", app_env=settings.app_env, version=app.version)
    try:
        yield
    finally:
        await app.state.http_client.aclose()
        await app.state.redis.aclose()
        await dispose_engines()
        log.info("api.shutdown")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)

    app = FastAPI(
        title="Chase API",
        version="0.1.0",
        description=(
            "Accounts-receivable assistant. REST, JSON, versioned at /api/v1. "
            "Authentication is a Clerk session JWT in `Authorization: Bearer`."
        ),
        lifespan=lifespan,
        # Interactive docs are a development convenience, not a production
        # surface. The schema itself stays available because `make gen-client`
        # reads it.
        docs_url="/docs" if settings.is_local else None,
        redoc_url="/redoc" if settings.is_local else None,
    )

    _register_middleware(app, settings)
    _register_exception_handlers(app)
    _register_routes(app)
    return app


def _register_middleware(app: FastAPI, settings: Settings) -> None:
    # Registered in reverse execution order: the LAST one added runs FIRST.
    # Execution order is therefore CORS -> RequestID -> Logging, matching API 1.3.

    @app.middleware("http")
    async def logging_middleware(request: Request, call_next: Any) -> Any:
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            log.exception(
                "request.failed",
                method=request.method,
                path=request.url.path,
                duration_ms=round((time.perf_counter() - started) * 1000, 2),
            )
            raise
        finally:
            clear_request_context()

        log.info(
            "request.completed",
            method=request.method,
            path=request.url.path,
            status_code=response.status_code,
            duration_ms=round((time.perf_counter() - started) * 1000, 2),
        )
        return response

    @app.middleware("http")
    async def request_id_middleware(request: Request, call_next: Any) -> Any:
        """Accept an upstream ``X-Request-ID`` or mint one.

        Honouring the inbound header is what lets a trace span a proxy and,
        later, a Celery task. The value is echoed back so a user can quote it in
        support -- and it is length-capped, because it ends up in log lines and
        in an ``audit_logs`` column that is 64 characters wide.
        """
        incoming = request.headers.get("X-Request-ID", "")
        request_id = incoming[:64] if incoming else str(new_id())
        request.state.request_id = request_id
        bind_request_context(request_id=request_id)

        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origin_list,
        allow_credentials=False,  # bearer tokens only; no cookies, so no CSRF (plan C12)
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Request-ID"],
        expose_headers=["X-Request-ID", "Retry-After"],
        max_age=600,
    )


def _register_exception_handlers(app: FastAPI) -> None:
    """One envelope, everywhere (API 2)."""

    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        request_id = getattr(request.state, "request_id", "")
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.envelope(request_id),
            headers=exc.headers or None,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """Field-level detail only.

        ``exc.errors()`` can carry the rejected input under ``ctx``/``input``,
        which for this API could include an invitation token. Only the location
        and the message are copied out.
        """
        details = [
            {
                "field": ".".join(str(part) for part in error.get("loc", ())[1:]) or "body",
                "issue": str(error.get("msg", "invalid")),
            }
            for error in exc.errors()
        ]
        request_id = getattr(request.state, "request_id", "")
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": ErrorCode.VALIDATION_ERROR.value,
                    "message": "Some fields are invalid.",
                    "details": details,
                    "request_id": request_id,
                }
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        """Catches framework-raised 404s and 405s so they carry the envelope too."""
        request_id = getattr(request.state, "request_id", "")
        code = {
            401: ErrorCode.UNAUTHENTICATED,
            403: ErrorCode.PERMISSION_DENIED,
            404: ErrorCode.NOT_FOUND,
            429: ErrorCode.RATE_LIMITED,
        }.get(exc.status_code, ErrorCode.BAD_REQUEST)

        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": code.value,
                    "message": str(exc.detail) if exc.detail else "Request failed.",
                    "request_id": request_id,
                }
            },
            headers=exc.headers,
        )

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        """The real exception is logged; the client gets a generic message.

        A stack trace or a database error string in a response body is an
        information leak, and for this product could echo a customer's data back
        over the wire. The ``request_id`` is the bridge between the two.
        """
        request_id = getattr(request.state, "request_id", "")
        log.exception(
            "request.unhandled_exception",
            path=request.url.path,
            method=request.method,
            error_type=type(exc).__name__,
        )
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": ErrorCode.INTERNAL_ERROR.value,
                    "message": "Something went wrong.",
                    "request_id": request_id,
                }
            },
        )


def _register_routes(app: FastAPI) -> None:
    # Liveness/readiness sit at the root, outside the versioned API: an
    # orchestrator probe should not have to know about API versions.
    app.include_router(health.router)

    app.include_router(me.router, prefix=API_V1_PREFIX)
    app.include_router(organizations.router, prefix=API_V1_PREFIX)
    app.include_router(memberships.router, prefix=API_V1_PREFIX)
    app.include_router(audit_logs.router, prefix=API_V1_PREFIX)
    app.include_router(integrations.router, prefix=API_V1_PREFIX)
    app.include_router(invoices.router, prefix=API_V1_PREFIX)
    app.include_router(customers.router, prefix=API_V1_PREFIX)
    app.include_router(receivables.router, prefix=API_V1_PREFIX)
    app.include_router(recommendations.router, prefix=API_V1_PREFIX)
    app.include_router(clerk.router, prefix=API_V1_PREFIX)
    app.include_router(quickbooks.router, prefix=API_V1_PREFIX)


app = create_app()
