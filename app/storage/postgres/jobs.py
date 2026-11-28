"""Owner-scoped durable job discovery and status reads."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from app.api.errors import APIError
from app.schemas.common import JobStatus, JobType, Pagination
from app.schemas.jobs import JobList, JobResponse, JobSummary
from app.storage.postgres.connection import DatabasePool
from app.storage.postgres.documents import _decode_cursor, _encode_cursor


class JobRepository:
    def __init__(self, pool: DatabasePool) -> None:
        self._pool = pool

    async def list(self, owner_id: UUID, page: Pagination,
                   state: JobStatus | None = None, job_type: JobType | None = None) -> JobList:
        position = _decode_cursor(page.cursor) if page.cursor else None
        async with self._pool.connection() as connection:
            if position:
                created_at, job_id = position
                cursor = await connection.execute(
                    """SELECT id, job_type, state, created_at, updated_at, result_key
                       FROM jobs WHERE owner_id=%s AND (%s IS NULL OR state=%s)
                         AND (%s IS NULL OR job_type=%s) AND (created_at,id)<(%s,%s)
                       ORDER BY created_at DESC,id DESC LIMIT %s""",
                    (owner_id, state, state, job_type, job_type, created_at, job_id, page.limit + 1),
                )
            else:
                cursor = await connection.execute(
                    """SELECT id, job_type, state, created_at, updated_at, result_key
                       FROM jobs WHERE owner_id=%s AND (%s IS NULL OR state=%s)
                         AND (%s IS NULL OR job_type=%s)
                       ORDER BY created_at DESC,id DESC LIMIT %s""",
                    (owner_id, state, state, job_type, job_type, page.limit + 1),
                )
            rows = await cursor.fetchall()
        has_more = len(rows) > page.limit
        rows = rows[:page.limit]
        items = [
            JobSummary(id=row[0], type=row[1], state=row[2], created_at=row[3],
                       updated_at=row[4], result_available=row[5] is not None)
            for row in rows
        ]
        next_cursor = _encode_cursor(rows[-1][3], rows[-1][0]) if has_more and rows else None
        return JobList(items=items, next_cursor=next_cursor)

    async def get(self, owner_id: UUID, job_id: UUID) -> JobResponse:
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """SELECT id,job_type,state,created_at,updated_at,result_key,error_code
                   FROM jobs WHERE id=%s AND owner_id=%s""",
                (job_id, owner_id),
            )
            row = await cursor.fetchone()
        if row is None:
            raise APIError(404, "JOB_NOT_FOUND", "Job was not found.")
        error = None
        if row[6]:
            from app.schemas.common import ErrorDetail

            error = ErrorDetail(code=row[6], message="The job could not be completed.")
        return JobResponse(
            id=row[0], type=row[1], state=row[2], created_at=row[3], updated_at=row[4],
            result_available=row[5] is not None, result=None, error=error,
        )
