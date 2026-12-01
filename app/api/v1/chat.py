from typing import Annotated

from fastapi import APIRouter, Depends, Request
from psycopg import Error as PsycopgError
from psycopg_pool import PoolTimeout

from app.api.dependencies import Principal, idempotency_key, require_principal, require_scopes
from app.api.errors import APIError
from app.schemas.chat import ChatRequest
from app.schemas.common import JobAccepted
from app.services.chat_jobs import ChatJobService

router = APIRouter(prefix="/chat", tags=["chat"])


@router.post(
    "",
    response_model=JobAccepted,
    status_code=202,
    dependencies=[Depends(require_scopes("pdf:write"))],
)
async def submit_question(
    request: Request,
    body: ChatRequest,
    key: Annotated[str, Depends(idempotency_key)],
    principal: Annotated[Principal, Depends(require_principal)],
) -> JobAccepted:
    settings = request.app.state.settings
    pool = getattr(request.app.state, "database_pool", None)
    store = getattr(request.app.state, "object_store", None)
    if pool is None:
        raise APIError(503, "DATABASE_UNAVAILABLE", "Answer jobs are not configured.")
    if store is None:
        raise APIError(503, "OBJECT_STORAGE_UNAVAILABLE", "Answer storage is not configured.")
    encryption_key = settings.app_data_encryption_key
    service = ChatJobService(
        pool, store, encryption_key.get_secret_value() if encryption_key else None,
        settings.job_max_retries + 1, settings,
    )
    try:
        return await service.submit(principal.owner_id, body, key)
    except (PsycopgError, PoolTimeout):
        raise APIError(503, "DATABASE_UNAVAILABLE", "Answer jobs are temporarily unavailable.", retryable=True) from None
