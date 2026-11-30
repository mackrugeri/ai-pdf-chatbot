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
from app.api.errors import APIError, not_implemented
from app.schemas.common import JobAccepted, JobStatus, JobType, Pagination
from app.schemas.jobs import JobList, JobResponse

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
        return await _repository(request).get(principal.owner_id, job_id)
    except (PsycopgError, PoolTimeout):
        raise APIError(503, "DATABASE_UNAVAILABLE", "Job storage is temporarily unavailable.", retryable=True) from None


@router.post(
    "/{job_id}/cancel",
    response_model=JobAccepted,
    status_code=202,
    dependencies=[Depends(require_scopes("pdf:write"))],
)
async def cancel_job(job_id: UUID) -> JobAccepted:
    not_implemented("Job cancellation")


def _repository(request: Request):
    pool = getattr(request.app.state, "database_pool", None)
    if pool is None:
        raise APIError(503, "DATABASE_UNAVAILABLE", "Job storage is not configured.")
    from app.storage.postgres.jobs import JobRepository

    return JobRepository(pool)
