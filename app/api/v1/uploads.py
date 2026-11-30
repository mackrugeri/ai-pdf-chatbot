from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from psycopg import Error as PsycopgError
from psycopg_pool import PoolTimeout

from app.api.dependencies import (
    Principal,
    idempotency_key,
    require_principal,
    require_scopes,
)
from app.api.errors import APIError
from app.schemas.documents import UploadCompleted, UploadCreated, UploadRequest
from app.services.uploads import UploadService

router = APIRouter(prefix="/uploads", tags=["uploads"])


@router.post(
    "",
    response_model=UploadCreated,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_scopes("pdf:write"))],
)
async def initiate_upload(
    request: Request,
    body: UploadRequest,
    key: Annotated[str, Depends(idempotency_key)],
    principal: Annotated[Principal, Depends(require_principal)],
) -> UploadCreated:
    service = _upload_service(request)
    try:
        return await service.initiate(principal.owner_id, body, key)
    except (PsycopgError, PoolTimeout):
        raise APIError(503, "DATABASE_UNAVAILABLE", "Upload service is temporarily unavailable.", retryable=True) from None


@router.post(
    "/{upload_id}/complete",
    response_model=UploadCompleted,
    status_code=202,
    dependencies=[Depends(require_scopes("pdf:write"))],
)
async def complete_upload(
    request: Request,
    upload_id: UUID,
    key: Annotated[str, Depends(idempotency_key)],
    principal: Annotated[Principal, Depends(require_principal)],
) -> UploadCompleted:
    service = _upload_service(request)
    try:
        return await service.complete(principal.owner_id, upload_id, key)
    except (PsycopgError, PoolTimeout):
        raise APIError(503, "DATABASE_UNAVAILABLE", "Upload service is temporarily unavailable.", retryable=True) from None


def _upload_service(request: Request) -> UploadService:
    pool = getattr(request.app.state, "database_pool", None)
    store = getattr(request.app.state, "object_store", None)
    settings = request.app.state.settings
    if pool is None:
        raise APIError(503, "DATABASE_UNAVAILABLE", "Upload service is not configured.")
    if store is None:
        raise APIError(503, "OBJECT_STORAGE_UNAVAILABLE", "File storage is not configured.")
    return UploadService(
        pool, store, settings.object_storage_signed_url_ttl_seconds,
        settings.job_max_retries + 1,
    )
