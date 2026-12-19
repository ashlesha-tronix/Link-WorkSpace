import os
import time
import logging
from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from backend.app.core.config import settings
from backend.app.routes import api_router
from backend.app.database import engine, get_db
from backend.app.services.sla_scheduler import sla_scheduler
from backend.app.services.support_service import support_retry_scheduler
from backend.app.services.email_service import email_service, validate_brevo_config
from backend.app.services.google_oauth import validate_google_oauth_config
from backend.app.services.legal_service import validate_legal_config
from backend.app.services.storage_service import StorageError, storage_service, validate_storage_configuration
from backend.app.middleware import (
    SecurityHeadersMiddleware,
    RateLimitMiddleware,
    DevQueryLoggingMiddleware,
    CatchAllErrorMiddleware,
    CSRFMiddleware,
)

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    sla_scheduler.configure_from_settings()
    if settings.SLA_BACKGROUND_MONITOR_ENABLED and not settings.is_testing:
        sla_scheduler.start()
    if not settings.is_testing:
        support_retry_scheduler.start()
    if settings.is_production:
        if not settings.resolve_frontend_base_url():
            logger.warning("Production startup notice: FRONTEND_BASE_URL could not be resolved from config.")
        if not validate_brevo_config().valid:
            logger.warning("Production startup notice: Brevo transactional email configuration is incomplete.")
        if not validate_google_oauth_config().enabled:
            logger.warning("Production startup notice: Google OAuth configuration is incomplete or unconfigured.")
        if not validate_legal_config(settings).valid:
            logger.warning("Production startup notice: Legal policy configuration (LEGAL_*) is incomplete or placeholder.")
        try:
            validate_storage_configuration()
        except StorageError as exc:
            logger.warning("Production startup notice: Object storage configuration check returned %s.", exc.code)
    logger.info("Application startup completed.")
    try:
        yield
    finally:
        await support_retry_scheduler.stop()
        await sla_scheduler.stop()
        await email_service.close()
        storage_service.set_s3_client(None)
        # Shutdown tasks: dispose engine pool after background tasks exit cleanly
        await engine.dispose()


def create_application() -> FastAPI:
    show_api_docs = not settings.is_production
    application = FastAPI(
        title=settings.PROJECT_NAME,
        version="1.0.0",
        openapi_url=f"{settings.API_V1_PREFIX}/openapi.json" if show_api_docs else None,
        docs_url=f"{settings.API_V1_PREFIX}/docs" if show_api_docs else None,
        redoc_url=f"{settings.API_V1_PREFIX}/redoc" if show_api_docs else None,
        lifespan=lifespan,
    )

    # CSRF double-submit & trusted origin middleware (inside CORS)
    application.add_middleware(CSRFMiddleware)

    # CORS Configuration
    if settings.BACKEND_CORS_ORIGINS:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=[str(origin) for origin in settings.BACKEND_CORS_ORIGINS],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["X-CSRF-Token"],
        )

    # Catch-all Error Handling Middleware (inside CORS middleware)
    application.add_middleware(CatchAllErrorMiddleware)

    # Enterprise Security Headers Middleware
    application.add_middleware(SecurityHeadersMiddleware)

    # Development-only request duration and query count logger
    application.add_middleware(DevQueryLoggingMiddleware)

    # Brute-force & Credential Stuffing Protection Middleware
    application.add_middleware(RateLimitMiddleware, max_requests=60, window_seconds=60)

    # Register API V1 Routers
    application.include_router(api_router, prefix=settings.API_V1_PREFIX)

    @application.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        if isinstance(exc.detail, dict):
            code = exc.detail.get("code", "error")
            message = exc.detail.get("message", str(exc.detail))
        else:
            code = "organization_required" if exc.status_code == 403 and "organization" in str(exc.detail).lower() else "error"
            message = str(exc.detail)

        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": code,
                    "message": message,
                },
                "detail": exc.detail,
            },
            headers=exc.headers,
        )

    @application.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "Request validation failed",
                },
                "detail": jsonable_encoder(exc.errors()),
            },
        )

    # Secure ticket storage directory
    uploads_dir = os.path.abspath(settings.UPLOAD_DIR)
    os.makedirs(os.path.join(uploads_dir, "tickets"), exist_ok=True)
    os.makedirs(os.path.join(uploads_dir, "files"), exist_ok=True)
    os.makedirs(os.path.join(uploads_dir, "tasks"), exist_ok=True)
    os.makedirs(os.path.join(uploads_dir, "avatars"), exist_ok=True)
    os.makedirs(os.path.join(uploads_dir, "org_logos"), exist_ok=True)

    @application.get("/health", tags=["Health"])
    async def health_check():
        return {
            "status": "healthy",
            "environment": settings.ENVIRONMENT,
            "version": "1.0.0",
            "database": "PostgreSQL (Neon)",
        }

    @application.get("/health/db", tags=["Health"])
    async def db_health_check(db: AsyncSession = Depends(get_db)):
        t0 = time.perf_counter()
        result = await db.execute(text("SELECT 1"))
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "database_status": "connected",
            "check": result.scalar(),
            "dialect": "postgresql",
            "latency_ms": latency_ms,
        }

    return application


app = create_application()
