"""PaySplit API application factory."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app import __version__
from app.api.v1.router import api_router
from app.core.config import get_settings
from app.core.errors import DomainError
from app.core.logging import configure_logging, get_logger
from app.db import probe
from app.schemas.common import ErrorResponse, HealthResponse

# Documented on every operation so a client can rely on one error shape.
COMMON_ERROR_RESPONSES: dict[int | str, dict] = {
    401: {"model": ErrorResponse, "description": "Missing, expired or invalid access token"},
    403: {"model": ErrorResponse, "description": "Not permitted, or KYC tier insufficient"},
    404: {"model": ErrorResponse, "description": "Not found, or not owned by this user"},
    409: {"model": ErrorResponse, "description": "Conflicts with the current state"},
    422: {"model": ErrorResponse, "description": "Invalid input, or a limit was exceeded"},
    429: {"model": ErrorResponse, "description": "Rate limit exceeded; see Retry-After"},
    500: {"model": ErrorResponse, "description": "Unexpected error, with a request id"},
    502: {"model": ErrorResponse, "description": "The payment or KYC provider failed"},
}

logger = get_logger(__name__)

DESCRIPTION = """
PaySplit is a salary distribution platform. A user's salary lands in a dedicated
collection account and is distributed automatically according to rules the user
configures: fixed amounts, percentages, savings.

Money is integer kobo end to end, every movement is a balanced double-entry
transaction, and payouts carry a deterministic provider reference so a retry can
never become a second payment.
"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    configure_logging(settings.log_level.upper())
    settings.require_live_providers()
    # Defence in depth with the check inside get_payment_provider(): an unsafe
    # sandbox configuration must stop the boot, not the first payment request.
    settings.require_sandbox_providers()
    logger.info(
        "application starting",
        extra={"extra_fields": {"environment": settings.app_env,
                                "provider_mode": settings.provider_mode}},
    )
    yield

    # The probe engine holds no pooled connections, so this is cheap; it exists so the
    # lifecycle is stated rather than implied, and so a reload cannot leave one behind.
    probe.dispose_probe_engine()


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        description=DESCRIPTION,
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
    )

    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    class RequestIdMiddleware(BaseHTTPMiddleware):
        """Give every request an id so a support report can be matched to a log line
        without either side disclosing anything sensitive."""

        async def dispatch(self, request: Request, call_next):
            request_id = request.headers.get("x-request-id") or uuid.uuid4().hex
            request.state.request_id = request_id[:64]
            response = await call_next(request)
            response.headers["X-Request-Id"] = request.state.request_id
            return response

    app.add_middleware(RequestIdMiddleware)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """One error shape everywhere. FastAPI's default ``{"detail": [...]}`` would
        make clients special-case input errors, so it is converted here."""
        return JSONResponse(
            status_code=422,
            content={
                "code": "validation_error",
                "message": "request validation failed",
                "details": {
                    "errors": [
                        {
                            "field": ".".join(str(part) for part in error.get("loc", [])[1:]),
                            "message": error.get("msg", ""),
                        }
                        for error in exc.errors()
                    ]
                },
            },
            headers={"X-Request-Id": getattr(request.state, "request_id", "") or ""},
        )

    @app.exception_handler(DomainError)
    async def domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
        if exc.status_code >= 500:
            logger.error(
                "provider failure",
                extra={"extra_fields": {"code": exc.code, "path": request.url.path}},
            )
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.to_payload(),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception) -> JSONResponse:
        """Last resort. The client gets a reference and nothing else; the detail
        stays in the server log, which is redacted."""
        request_id = getattr(request.state, "request_id", None)
        logger.error(
            "unhandled error",
            extra={
                "extra_fields": {
                    "request_id": request_id,
                    "path": request.url.path,
                    "method": request.method,
                    "error_type": type(exc).__name__,
                }
            },
            exc_info=exc,
        )
        return JSONResponse(
            status_code=500,
            content={
                "code": "internal_error",
                "message": "an unexpected error occurred",
                "request_id": request_id,
            },
            headers={"X-Request-Id": request_id or ""},
        )

    @app.get("/health", response_model=HealthResponse, tags=["system"])
    def health() -> HealthResponse:
        """Liveness only: the process is up and its configuration loaded.

        This endpoint does not touch the database, and ``database`` is null rather than
        claiming a check it did not make. Render polls this path, so it must not fail
        for a reason a restart cannot fix: a database outage is reported by
        ``/health/ready``, and restarting the process would not mend it.
        """
        return HealthResponse(
            status="ok",
            version=__version__,
            environment=settings.app_env,
            provider_mode=settings.provider_mode,
            payment_provider_mode=settings.effective_payment_mode,
            transfer_provider_mode=settings.effective_transfer_mode,
            kyc_provider_mode=settings.effective_kyc_mode,
            email_provider_mode=settings.effective_email_mode,
            database=None,
        )

    @app.get("/health/ready", response_model=HealthResponse, tags=["system"])
    def readiness(response: Response) -> HealthResponse:
        """Readiness: the process is up *and* the database answers.

        Answers 503 when it does not, because a health check that reports 200 while
        every request fails is worse than no health check. The probe is bounded at
        every stage it can be (see ``app/db/probe.py``); Render does not poll this
        path, so a 503 here is a signal for an operator, not a restart instruction.
        """
        database = probe.database_state()
        reachable = database == probe.REACHABLE
        if not reachable:
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthResponse(
            status="ok" if reachable else "degraded",
            version=__version__,
            environment=settings.app_env,
            provider_mode=settings.provider_mode,
            payment_provider_mode=settings.effective_payment_mode,
            transfer_provider_mode=settings.effective_transfer_mode,
            kyc_provider_mode=settings.effective_kyc_mode,
            email_provider_mode=settings.effective_email_mode,
            database=database,
        )

    app.include_router(
        api_router,
        prefix=settings.api_v1_prefix,
        responses=COMMON_ERROR_RESPONSES,
    )

    # Staging-only test surface. Not mounted anywhere else, so the route does not
    # exist in production rather than merely being guarded there.
    if settings.is_staging:
        from app.api.v1.internal_test import router as staging_test_router

        app.include_router(staging_test_router, prefix=settings.api_v1_prefix)
    return app


app = create_app()
