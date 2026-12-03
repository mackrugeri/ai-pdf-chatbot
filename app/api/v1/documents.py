from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from psycopg import Error as PsycopgError
from psycopg_pool import PoolTimeout

from app.api.dependencies import (
    Principal,
    idempotency_key,
    pagination,
    require_principal,
    require_scopes,
)
from app.api.errors import APIError
from app.schemas.common import JobAccepted, Pagination
from app.schemas.documents import DocumentList, DocumentResponse, DownloadResponse
from app.services.deletion import DocumentDeletionService
from app.storage.chroma.client import ChromaClient
from app.storage.object_store.client import ObjectStoreUnavailable

router = APIRouter(prefix="/documents", tags=["documents"])


@router.get(
    "", response_model=DocumentList, dependencies=[Depends(require_scopes("pdf:read"))]
)
async def list_documents(
    request: Request,
    page: Annotated[Pagination, Depends(pagination)],
    principal: Annotated[Principal, Depends(require_principal)],
) -> DocumentList:
    try:
        return await _repository(request).list(principal.owner_id, page)
    except (PsycopgError, PoolTimeout):
        raise APIError(503, "DATABASE_UNAVAILABLE", "Document storage is temporarily unavailable.", retryable=True) from None


@router.get(
    "/{document_id}",
    response_model=DocumentResponse,
    dependencies=[Depends(require_scopes("pdf:read"))],
)
async def get_document(
    request: Request,
    document_id: UUID,
    principal: Annotated[Principal, Depends(require_principal)],
) -> DocumentResponse:
    try:
        return await _repository(request).get(principal.owner_id, document_id)
    except (PsycopgError, PoolTimeout):
        raise APIError(503, "DATABASE_UNAVAILABLE", "Document storage is temporarily unavailable.", retryable=True) from None


@router.get(
    "/{document_id}/download",
    response_model=DownloadResponse,
    dependencies=[Depends(require_scopes("pdf:read"))],
)
async def download_document(
    request: Request,
    document_id: UUID,
    principal: Annotated[Principal, Depends(require_principal)],
) -> DownloadResponse:
    store = getattr(request.app.state, "object_store", None)
    if store is None:
        raise APIError(503, "OBJECT_STORAGE_UNAVAILABLE", "File storage is not configured.")
    try:
        key, version = await _repository(request).get_object_reference(principal.owner_id, document_id)
        url = await store.presign_get(key, version)
    except (PsycopgError, PoolTimeout):
        raise APIError(503, "DATABASE_UNAVAILABLE", "Document storage is temporarily unavailable.", retryable=True) from None
    except ObjectStoreUnavailable:
        raise APIError(503, "OBJECT_STORAGE_UNAVAILABLE", "File storage is temporarily unavailable.", retryable=True) from None
    ttl = request.app.state.settings.object_storage_signed_url_ttl_seconds
    return DownloadResponse(download_url=url, expires_at=datetime.now(UTC) + timedelta(seconds=ttl))


@router.post(
    "/{document_id}/retry",
    response_model=JobAccepted,
    status_code=202,
    dependencies=[Depends(require_scopes("pdf:write"))],
)
async def retry_document(
    request: Request,
    document_id: UUID,
    principal: Annotated[Principal, Depends(require_principal)],
    key: Annotated[str, Depends(idempotency_key)],
) -> JobAccepted:
    pool = getattr(request.app.state, "database_pool", None)
    if pool is None:
        raise APIError(503, "DATABASE_UNAVAILABLE", "Document storage is not configured.")
    try:
        from app.services.retries import IngestionRetryService

        settings = request.app.state.settings
        job_id = await IngestionRetryService(
            pool, max_attempts=settings.job_max_retries + 1
        ).retry(principal.owner_id, document_id, key)
        return JobAccepted(job_id=job_id, document_id=document_id)
    except (PsycopgError, PoolTimeout):
        raise APIError(503, "DATABASE_UNAVAILABLE", "Document storage is temporarily unavailable.", retryable=True) from None


@router.delete(
    "/{document_id}",
    response_model=JobAccepted,
    status_code=202,
    dependencies=[Depends(require_scopes("pdf:write"))],
)
async def delete_document(
    request: Request,
    document_id: UUID,
    principal: Annotated[Principal, Depends(require_principal)],
    key: Annotated[str, Depends(idempotency_key)],
) -> JobAccepted:
    pool = getattr(request.app.state, "database_pool", None)
    store = getattr(request.app.state, "object_store", None)
    journal = getattr(request.app.state, "deletion_journal", None)
    settings = request.app.state.settings
    if pool is None:
        raise APIError(503, "DATABASE_UNAVAILABLE", "Document storage is not configured.")
    if store is None or journal is None:
        raise APIError(503, "DELETION_STORAGE_UNAVAILABLE", "Document deletion storage is not configured.")
    try:
        job_id = await DocumentDeletionService(
            pool, store, ChromaClient(settings), journal
        ).request(principal.owner_id, document_id, key)
        return JobAccepted(job_id=job_id, document_id=document_id)
    except (PsycopgError, PoolTimeout):
        raise APIError(503, "DATABASE_UNAVAILABLE", "Document storage is temporarily unavailable.", retryable=True) from None
    except ObjectStoreUnavailable:
        raise APIError(503, "DELETION_STORAGE_UNAVAILABLE", "The deletion intent could not be stored safely.", retryable=True) from None


def _repository(request: Request):
    pool = getattr(request.app.state, "database_pool", None)
    if pool is None:
        raise APIError(503, "DATABASE_UNAVAILABLE", "Document storage is not configured.")
    from app.storage.postgres.documents import DocumentRepository

    return DocumentRepository(pool)
