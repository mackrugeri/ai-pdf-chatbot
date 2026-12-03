"""FastAPI application factory. No network or database connections open on import."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

from fastapi import FastAPI, Request
from starlette.middleware.base import RequestResponseEndpoint
from starlette.responses import Response

from app.api.errors import APIError, error_response, register_error_handlers
from app.api.health import router as health_router
from app.api.v1.router import router as api_router
from app.auth.verifier import OIDCTokenVerifier
from app.config import Settings
from app.schemas.common import ErrorResponse
from app.storage.object_store.client import S3ObjectStore
from app.storage.object_store.journal import S3DeletionJournal
from app.storage.postgres.connection import DatabasePool

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    config = settings if settings is not None else Settings()
    development_docs = config.app_env != "production"

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        database_pool = None
        oidc_verifier = None
        object_store = None
        deletion_journal = None
        try:
            if config.database_url is not None:
                database_pool = DatabasePool(config)
                await database_pool.open()
            if config.object_storage_endpoint and config.object_storage_bucket:
                object_store = S3ObjectStore(config)
            if config.deletion_journal_endpoint and config.deletion_journal_bucket:
                deletion_journal = S3DeletionJournal(config)
            if config.oidc_issuer and config.oidc_audience and config.oidc_jwks_url:
                oidc_verifier = OIDCTokenVerifier(config)
                await oidc_verifier.open()
            application.state.database_pool = database_pool
            application.state.oidc_verifier = oidc_verifier
            application.state.object_store = object_store
            application.state.deletion_journal = deletion_journal
            yield
        finally:
            if oidc_verifier is not None:
                await oidc_verifier.close()
            if database_pool is not None:
                await database_pool.close()

    application = FastAPI(
        title=config.app_name,
        version="0.1.0",
        description="Protected API scaffold with OIDC access-token verification.",
        docs_url="/docs" if development_docs else None,
        redoc_url="/redoc" if development_docs else None,
        openapi_url="/openapi.json" if development_docs else None,
        debug=False,
        lifespan=lifespan,
        responses={503: {"model": ErrorResponse}},
    )
    application.state.settings = config
    application.state.database_pool = None
    application.state.oidc_verifier = None
    application.state.object_store = None
    application.state.deletion_journal = None
    register_error_handlers(application)

    @application.middleware("http")
    async def request_context(
        request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        request.state.request_id = uuid4()
        try:
            response = await call_next(request)
        except Exception:  # noqa: BLE001 - sanitize unexpected request failures
            logger.error("Unhandled API error; request_id=%s", request.state.request_id)
            response = error_response(
                request, APIError(500, "INTERNAL_ERROR", "An internal error occurred.")
            )
        response.headers["X-Request-ID"] = str(request.state.request_id)
        return response

    application.include_router(health_router)
    application.include_router(api_router)
    return application


app = create_app()
