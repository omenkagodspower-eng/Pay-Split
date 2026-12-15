"""PaySplit API application factory."""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app import __version__
from app.api.v1.router import api_router
from app.core.config import get_settings
from app.core.errors import DomainError
from app.core.logging import configure_logging, get_logger
from app.schemas.common import HealthResponse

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
    configure_logging("INFO" if settings.is_production else "DEBUG")
    settings.require_live_providers()
    logger.info(
        "application starting",
        extra={"extra_fields": {"environment": settings.app_env,
                                "provider_mode": settings.provider_mode}},
    )
    yield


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

    @app.exception_handler(DomainError)
    async def domain_error_handler(request: Request, exc: DomainError) -> JSONResponse:
        if exc.status_code >= 500:
            logger.error(
                "provider failure",
                extra={"extra_fields": {"code": exc.code, "path": request.url.path}},
            )
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())

    @app.get("/health", response_model=HealthResponse, tags=["system"])
    def health() -> HealthResponse:
        return HealthResponse(
            status="ok",
            version=__version__,
            environment=settings.app_env,
            provider_mode=settings.provider_mode,
        )

    app.include_router(api_router, prefix=settings.api_v1_prefix)
    return app


app = create_app()
