from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from psycopg import Error as PsycopgError
from psycopg_pool import PoolTimeout

from app.api.dependencies import (
    Principal,
    pagination,
    require_principal,
    require_scopes,
)
from app.api.errors import APIError
from app.schemas.chat import ChatResult
from app.schemas.common import ErrorDetail, JobAccepted, JobStatus, JobType, Pagination
from app.schemas.jobs import JobList, JobResponse
from app.services.secure_payloads import PayloadCipher
from app.storage.object_store.client import ObjectStoreUnavailable
from app.storage.postgres.chat import ChatRepository

router = APIRouter(prefix="/jobs", tags=["jobs"])


@router.get(
    "", response_model=JobList, dependencies=[Depends(require_scopes("pdf:read"))]
)
async def list_jobs(
    request: Request,
    page: Annotated[Pagination, Depends(pagination)],
    principal: Annotated[Principal, Depends(require_principal)],
    state: Annotated[JobStatus | None, Query()] = None,
    job_type: Annotated[JobType | None, Query(alias="type")] = None,
) -> JobList:
    try:
        return await _repository(request).list(principal.owner_id, page, state, job_type)
    except (PsycopgError, PoolTimeout):
        raise APIError(503, "DATABASE_UNAVAILABLE", "Job storage is temporarily unavailable.", retryable=True) from None


@router.get(
    "/{job_id}",
    response_model=JobResponse,
    dependencies=[Depends(require_scopes("pdf:read"))],
)
async def get_job(
    request: Request,
    job_id: UUID,
    principal: Annotated[Principal, Depends(require_principal)],
) -> JobResponse:
    try:
        repository = _repository(request)
        job = await repository.get(principal.owner_id, job_id)
        if not job.result_available:
            return job
        if job.expires_at and job.expires_at <= datetime.now(UTC):
            raise APIError(410, "RESULT_EXPIRED", "The retained answer result has expired.")
        settings = request.app.state.settings
        store = getattr(request.app.state, "object_store", None)
        if store is None or settings.app_data_encryption_key is None:
            raise APIError(503, "RESULT_UNAVAILABLE", "The answer result is temporarily unavailable.", retryable=True)
        chat_repository = ChatRepository(request.app.state.database_pool)
        if not await chat_repository.result_sources_current(job_id):
            return job.model_copy(update={
                "result_available": False,
                "error": ErrorDetail(code="SOURCE_VERSION_CHANGED", message="A source document is no longer available."),
            })
        reference = await chat_repository.result_reference(principal.owner_id, job_id)
        if reference is None:
            return job.model_copy(update={"result_available": False})
        key, version, expires_at = reference
        if not key or not version or (expires_at and expires_at <= datetime.now(UTC)):
            raise APIError(410, "RESULT_EXPIRED", "The retained answer result has expired.")
        encrypted = await store.read_private(key, version, 64 * 1024)
        plaintext = PayloadCipher(settings.app_data_encryption_key.get_secret_value()).decrypt(
            encrypted, context=f"answer-result:{job_id}"
        )
        result = ChatResult.model_validate_json(plaintext)
        return job.model_copy(update={"result": result})
    except (PsycopgError, PoolTimeout):
        raise APIError(503, "DATABASE_UNAVAILABLE", "Job storage is temporarily unavailable.", retryable=True) from None
    except ObjectStoreUnavailable:
        raise APIError(503, "RESULT_UNAVAILABLE", "The answer result is temporarily unavailable.", retryable=True) from None
    except (ValueError, TypeError):
        raise APIError(503, "RESULT_UNAVAILABLE", "The answer result could not be verified.", retryable=True) from None


@router.post(
    "/{job_id}/cancel",
    response_model=JobAccepted,
    status_code=202,
    dependencies=[Depends(require_scopes("pdf:write"))],
)
async def cancel_job(
    request: Request,
    job_id: UUID,
    principal: Annotated[Principal, Depends(require_principal)],
) -> JobAccepted:
    try:
        document_id = await _repository(request).cancel(principal.owner_id, job_id)
        return JobAccepted(job_id=job_id, document_id=document_id)
    except (PsycopgError, PoolTimeout):
        raise APIError(503, "DATABASE_UNAVAILABLE", "Job storage is temporarily unavailable.", retryable=True) from None


def _repository(request: Request):
    pool = getattr(request.app.state, "database_pool", None)
    if pool is None:
        raise APIError(503, "DATABASE_UNAVAILABLE", "Job storage is not configured.")
    from app.storage.postgres.jobs import JobRepository

    return JobRepository(pool)
