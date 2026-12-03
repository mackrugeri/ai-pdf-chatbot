"""Owner-scoped durable job discovery and status reads."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4

from app.api.errors import APIError
from app.schemas.common import JobStatus, JobType, Pagination
from app.schemas.jobs import JobList, JobResponse, JobSummary
from app.storage.postgres.connection import DatabasePool
from app.storage.postgres.documents import _decode_cursor, _encode_cursor


@dataclass(frozen=True)
class IngestionLease:
    job_id: UUID
    owner_id: UUID
    document_id: UUID
    lease_token: UUID
    attempt_count: int
    max_attempts: int


@dataclass(frozen=True)
class AnswerLease:
    job_id: UUID
    owner_id: UUID
    lease_token: UUID
    attempt_count: int
    max_attempts: int


@dataclass(frozen=True)
class ExpiredAnswerResult:
    job_id: UUID
    object_key: str
    version_id: str
    lease_token: UUID


class JobRepository:
    def __init__(self, pool: DatabasePool) -> None:
        self._pool = pool

    async def claim_ingestion(self, job_id: UUID, lease_seconds: int) -> IngestionLease | None:
        token = uuid4()
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                """SELECT j.owner_id,j.document_id,j.attempt_count,j.max_attempts,d.state
                   FROM jobs j JOIN documents d ON d.id=j.document_id AND d.owner_id=j.owner_id
                   WHERE j.id=%s AND j.job_type='ingestion'
                     AND j.state IN ('queued','retrying') AND j.available_at<=now()
                   FOR UPDATE OF j""",
                (job_id,),
            )
            row = await cursor.fetchone()
            if row is None or row[1] is None:
                return None
            owner_id, document_id, attempts, max_attempts, _ = row
            if row[4] in {"deleting", "deleted"}:
                await connection.execute(
                    """UPDATE jobs SET state='cancelled',lease_token=NULL,lease_expires_at=NULL,
                       completed_at=now(),updated_at=now() WHERE id=%s""",
                    (job_id,),
                )
                return None
            if attempts >= max_attempts:
                await connection.execute(
                    """UPDATE jobs SET state='failed',error_code='RETRY_LIMIT_REACHED',
                       completed_at=now(),updated_at=now() WHERE id=%s""",
                    (job_id,),
                )
                await connection.execute(
                    "UPDATE documents SET state='failed',updated_at=now() WHERE id=%s AND state<>'deleted'",
                    (document_id,),
                )
                return None
            cursor = await connection.execute(
                """UPDATE jobs SET state='running',lease_token=%s,
                   lease_expires_at=now()+(%s * interval '1 second'),heartbeat_at=now(),
                   started_at=COALESCE(started_at,now()),attempt_count=attempt_count+1,
                   updated_at=now() WHERE id=%s RETURNING attempt_count""",
                (token, lease_seconds, job_id),
            )
            attempts = (await cursor.fetchone())[0]
            await connection.execute(
                "UPDATE documents SET state='processing',updated_at=now() WHERE id=%s AND state IN ('queued','processing')",
                (document_id,),
            )
        return IngestionLease(job_id, owner_id, document_id, token, attempts, max_attempts)

    async def claim_answer(self, job_id: UUID, lease_seconds: int) -> AnswerLease | None:
        token = uuid4()
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                """SELECT owner_id,attempt_count,max_attempts FROM jobs
                   WHERE id=%s AND job_type='answer' AND state IN ('queued','retrying')
                     AND available_at<=now() FOR UPDATE""",
                (job_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            owner_id, attempts, max_attempts = row
            if attempts >= max_attempts:
                await connection.execute(
                    "UPDATE jobs SET state='failed',error_code='RETRY_LIMIT_REACHED',completed_at=now(),updated_at=now() WHERE id=%s",
                    (job_id,),
                )
                return None
            cursor = await connection.execute(
                """UPDATE jobs SET state='running',lease_token=%s,
                   lease_expires_at=now()+(%s * interval '1 second'),heartbeat_at=now(),
                   started_at=COALESCE(started_at,now()),attempt_count=attempt_count+1,updated_at=now()
                   WHERE id=%s RETURNING attempt_count""",
                (token, lease_seconds, job_id),
            )
            attempts = (await cursor.fetchone())[0]
        return AnswerLease(job_id, owner_id, token, attempts, max_attempts)

    async def heartbeat(self, job_id: UUID, token: UUID, lease_seconds: int) -> bool:
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """UPDATE jobs SET lease_expires_at=now()+(%s * interval '1 second'),
                   heartbeat_at=now(),updated_at=now()
                   WHERE id=%s AND state='running' AND lease_token=%s""",
                (lease_seconds, job_id, token),
            )
            return cursor.rowcount == 1

    async def cancel(self, owner_id: UUID, job_id: UUID) -> UUID | None:
        """Fence active work and return its optional document ID."""
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                """SELECT job_type,state,document_id FROM jobs
                   WHERE id=%s AND owner_id=%s FOR UPDATE""",
                (job_id, owner_id),
            )
            row = await cursor.fetchone()
            if row is None:
                raise APIError(404, "JOB_NOT_FOUND", "Job was not found.")
            job_type, state, document_id = row
            if job_type not in {"ingestion", "answer"}:
                raise APIError(409, "JOB_NOT_CANCELLABLE", "This job cannot be cancelled.")
            if state not in {"queued", "retrying", "running", "cancelling", "cancelled"}:
                raise APIError(409, "JOB_NOT_ACTIVE", "Only active jobs can be cancelled.")
            if state in {"queued", "retrying", "running", "cancelling"}:
                await connection.execute(
                    """UPDATE jobs SET state='cancelled',error_code='CANCELLED',
                       lease_token=NULL,lease_expires_at=NULL,completed_at=now(),updated_at=now()
                       WHERE id=%s AND owner_id=%s""",
                    (job_id, owner_id),
                )
                if job_type == "ingestion" and document_id is not None:
                    await connection.execute(
                        """UPDATE documents SET state=CASE
                               WHEN active_version_id IS NULL THEN 'failed' ELSE 'ready' END,
                             updated_at=now()
                           WHERE id=%s AND owner_id=%s AND deleted_at IS NULL
                             AND state IN ('queued','processing')""",
                        (document_id, owner_id),
                    )
            return document_id

    async def claim_expired_answer_results(
        self, lease_seconds: int = 120, limit: int = 100
    ) -> list[ExpiredAnswerResult]:
        """Claim a bounded batch; object deletion runs outside the DB transaction."""
        claimed: list[ExpiredAnswerResult] = []
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                """SELECT id,result_key,result_version_id FROM jobs
                   WHERE job_type='answer' AND result_key IS NOT NULL
                     AND result_version_id IS NOT NULL
                     AND result_expires_at<=now()
                     AND (result_cleanup_lease_expires_at IS NULL
                          OR result_cleanup_lease_expires_at<=now())
                   ORDER BY result_expires_at,id LIMIT %s FOR UPDATE SKIP LOCKED""",
                (limit,),
            )
            rows = await cursor.fetchall()
            for job_id, object_key, version_id in rows:
                token = uuid4()
                await connection.execute(
                    """UPDATE jobs SET result_cleanup_lease_token=%s,
                         result_cleanup_lease_expires_at=now()+(%s * interval '1 second')
                       WHERE id=%s""",
                    (token, lease_seconds, job_id),
                )
                claimed.append(ExpiredAnswerResult(job_id, object_key, version_id, token))
        return claimed

    async def complete_answer_result_cleanup(
        self, job_id: UUID, token: UUID
    ) -> bool:
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """UPDATE jobs SET result_key=NULL,result_version_id=NULL,
                     result_cleanup_lease_token=NULL,result_cleanup_lease_expires_at=NULL,
                     updated_at=now()
                   WHERE id=%s AND result_cleanup_lease_token=%s
                     AND result_expires_at<=now()""",
                (job_id, token),
            )
            return cursor.rowcount == 1

    async def release_answer_result_cleanup(
        self, job_id: UUID, token: UUID
    ) -> None:
        async with self._pool.connection() as connection:
            await connection.execute(
                """UPDATE jobs SET result_cleanup_lease_token=NULL,
                     result_cleanup_lease_expires_at=NULL
                   WHERE id=%s AND result_cleanup_lease_token=%s""",
                (job_id, token),
            )

    async def set_progress(self, job_id: UUID, token: UUID, current: int, total: int) -> bool:
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """UPDATE jobs SET progress_current=%s,progress_total=%s,updated_at=now()
                   WHERE id=%s AND state='running' AND lease_token=%s AND %s<=%s""",
                (current, total, job_id, token, current, total),
            )
            return cursor.rowcount == 1

    async def recover_expired_leases(self) -> int:
        """Requeue work whose worker stopped heartbeating; stale deliveries are safe."""
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                """SELECT id,owner_id,document_id,attempt_count,max_attempts
                   FROM jobs WHERE state='running' AND lease_expires_at<=now()
                     AND job_type IN ('ingestion','answer')
                   ORDER BY lease_expires_at,id LIMIT 100 FOR UPDATE SKIP LOCKED"""
            )
            expired = await cursor.fetchall()
            for job_id, _owner, document_id, attempts, max_attempts in expired:
                terminal = attempts >= max_attempts
                delay = min(300, 2 ** min(attempts, 8))
                await connection.execute(
                    """UPDATE jobs SET state=%s,error_code=%s,lease_token=NULL,
                       lease_expires_at=NULL,available_at=now()+(%s * interval '1 second'),
                       completed_at=CASE WHEN %s THEN now() ELSE NULL END,updated_at=now()
                       WHERE id=%s""",
                    ('failed' if terminal else 'retrying', 'WORKER_LEASE_EXPIRED' if terminal else None,
                     delay, terminal, job_id),
                )
                await connection.execute(
                    "UPDATE documents SET state=%s,updated_at=now() WHERE id=%s AND state IN ('processing','queued')",
                    ('failed' if terminal else 'queued', document_id),
                )
                if not terminal:
                    await connection.execute(
                        """INSERT INTO outbox_events(id,job_id,event_type,payload,available_at)
                           VALUES (%s,%s,'job.queued',jsonb_build_object('job_id',%s::text),
                             now()+(%s * interval '1 second'))""",
                        (uuid4(), job_id, job_id, delay),
                    )
            return len(expired)

    async def list(self, owner_id: UUID, page: Pagination,
                   state: JobStatus | None = None, job_type: JobType | None = None) -> JobList:
        position = _decode_cursor(page.cursor) if page.cursor else None
        async with self._pool.connection() as connection:
            if position:
                created_at, job_id = position
                cursor = await connection.execute(
                    """SELECT id, job_type, state, created_at, updated_at, result_key,
                              progress_current,progress_total
                       FROM jobs WHERE owner_id=%s AND (%s::text IS NULL OR state=%s)
                         AND (%s::text IS NULL OR job_type=%s) AND (created_at,id)<(%s,%s)
                       ORDER BY created_at DESC,id DESC LIMIT %s""",
                    (owner_id, state, state, job_type, job_type, created_at, job_id, page.limit + 1),
                )
            else:
                cursor = await connection.execute(
                    """SELECT id, job_type, state, created_at, updated_at, result_key,
                              progress_current,progress_total
                       FROM jobs WHERE owner_id=%s AND (%s::text IS NULL OR state=%s)
                         AND (%s::text IS NULL OR job_type=%s)
                       ORDER BY created_at DESC,id DESC LIMIT %s""",
                    (owner_id, state, state, job_type, job_type, page.limit + 1),
                )
            rows = await cursor.fetchall()
        has_more = len(rows) > page.limit
        rows = rows[:page.limit]
        items = [
            JobSummary(id=row[0], type=row[1], state=row[2], created_at=row[3],
                       updated_at=row[4], result_available=row[5] is not None,
                       progress_current=row[6],progress_total=row[7])
            for row in rows
        ]
        next_cursor = _encode_cursor(rows[-1][3], rows[-1][0]) if has_more and rows else None
        return JobList(items=items, next_cursor=next_cursor)

    async def get(self, owner_id: UUID, job_id: UUID) -> JobResponse:
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """SELECT id,job_type,state,created_at,updated_at,result_key,error_code,
                          progress_current,progress_total,result_expires_at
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
            result_available=row[5] is not None, progress_current=row[7],
            progress_total=row[8], expires_at=row[9], result=None, error=error,
        )
