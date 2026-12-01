"""Owner-authorized snapshots of ready document versions for answer jobs."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4

from app.storage.postgres.connection import DatabasePool


@dataclass(frozen=True)
class SelectedDocument:
    document_id: UUID
    version_id: UUID
    attempt_id: UUID
    index_fingerprint: str
    vector_namespace: str
    filename: str


@dataclass(frozen=True)
class AnswerSnapshot:
    owner_id: UUID
    payload_key: str
    payload_version_id: str
    documents: tuple[SelectedDocument, ...]


class ChatRepository:
    def __init__(self, pool: DatabasePool) -> None:
        self._pool = pool

    async def ready_documents(self, owner_id: UUID, document_ids: list[UUID]) -> list[SelectedDocument]:
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """SELECT d.id,d.active_version_id,v.attempt_id,v.index_fingerprint,
                          v.vector_namespace,d.original_filename
                   FROM documents d JOIN document_versions v
                     ON v.document_id=d.id AND v.id=d.active_version_id
                   WHERE d.owner_id=%s AND d.id=ANY(%s) AND d.state='ready'
                     AND d.deleted_at IS NULL AND v.state='ready'
                   ORDER BY d.id""",
                (owner_id, document_ids),
            )
            rows = await cursor.fetchall()
        return [SelectedDocument(*row[:3], row[3].strip(), *row[4:]) for row in rows]

    async def snapshot_is_current(self, connection, owner_id: UUID,
                                  selected: list[SelectedDocument]) -> bool:
        for item in selected:
            cursor = await connection.execute(
                """SELECT 1 FROM documents d JOIN document_versions v
                     ON v.document_id=d.id AND v.id=d.active_version_id
                   WHERE d.owner_id=%s AND d.id=%s AND d.state='ready'
                     AND d.deleted_at IS NULL AND v.state='ready' AND v.id=%s
                     AND v.attempt_id=%s AND v.index_fingerprint=%s""",
                (owner_id, item.document_id, item.version_id, item.attempt_id, item.index_fingerprint),
            )
            if await cursor.fetchone() is None:
                return False
        return True

    async def snapshots_current(self, owner_id: UUID, selected: list[SelectedDocument]) -> bool:
        async with self._pool.connection() as connection:
            return await self.snapshot_is_current(connection, owner_id, selected)

    async def answer_snapshot(self, job_id: UUID, token: UUID) -> AnswerSnapshot:
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """SELECT owner_id,payload_key,payload_version_id FROM jobs
                   WHERE id=%s AND job_type='answer' AND state='running' AND lease_token=%s""",
                (job_id, token),
            )
            row = await cursor.fetchone()
            if row is None or row[1] is None or row[2] is None:
                raise RuntimeError("ANSWER_INPUT_UNAVAILABLE")
            owner_id, payload_key, payload_version = row
            cursor = await connection.execute(
                """SELECT jd.document_id,jd.document_version_id,jd.attempt_id,
                          jd.index_fingerprint,jd.vector_namespace,d.original_filename
                   FROM job_documents jd JOIN documents d
                     ON d.id=jd.document_id AND d.owner_id=jd.owner_id
                   WHERE jd.job_id=%s AND jd.owner_id=%s ORDER BY jd.document_id""",
                (job_id, owner_id),
            )
            documents = tuple(
                SelectedDocument(*item[:3], item[3].strip(), *item[4:])
                for item in await cursor.fetchall()
            )
        if not documents:
            raise RuntimeError("ANSWER_DOCUMENTS_UNAVAILABLE")
        return AnswerSnapshot(owner_id, payload_key, payload_version, documents)

    async def complete_answer(self, job_id: UUID, token: UUID, result_key: str,
                              result_version: str, expires_hours: int = 24) -> bool:
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                "SELECT state,lease_token FROM jobs WHERE id=%s FOR UPDATE", (job_id,)
            )
            job = await cursor.fetchone()
            if job is None or job[0] != "running" or job[1] != token:
                return False
            cursor = await connection.execute(
                """SELECT count(*) FROM job_documents jd JOIN documents d
                     ON d.id=jd.document_id AND d.owner_id=jd.owner_id
                   JOIN document_versions v ON v.document_id=jd.document_id
                     AND v.id=jd.document_version_id AND v.attempt_id=jd.attempt_id
                   WHERE jd.job_id=%s AND d.state='ready' AND d.deleted_at IS NULL
                     AND d.active_version_id=jd.document_version_id AND v.state='ready'""",
                (job_id,),
            )
            valid = (await cursor.fetchone())[0]
            cursor = await connection.execute(
                "SELECT count(*) FROM job_documents WHERE job_id=%s", (job_id,)
            )
            expected = (await cursor.fetchone())[0]
            if not expected or valid != expected:
                await connection.execute(
                    """UPDATE jobs SET state='failed',error_code='SOURCE_VERSION_CHANGED',
                       lease_token=NULL,lease_expires_at=NULL,completed_at=now(),updated_at=now()
                       WHERE id=%s""",
                    (job_id,),
                )
                return False
            await connection.execute(
                """UPDATE jobs SET state='succeeded',error_code=NULL,result_key=%s,
                   result_version_id=%s,result_expires_at=now()+(%s * interval '1 hour'),
                   progress_current=progress_total,lease_token=NULL,lease_expires_at=NULL,
                   heartbeat_at=now(),completed_at=now(),updated_at=now() WHERE id=%s""",
                (result_key, result_version, expires_hours, job_id),
            )
        return True

    async def fail_answer(self, job_id: UUID, token: UUID, code: str,
                          max_attempts: int, permanent: bool = False) -> bool:
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                "SELECT state,lease_token,attempt_count FROM jobs WHERE id=%s FOR UPDATE", (job_id,)
            )
            row = await cursor.fetchone()
            if row is None or row[0] != "running" or row[1] != token:
                return False
            terminal = permanent or row[2] >= max_attempts
            delay = min(300, 2 ** min(row[2], 8))
            await connection.execute(
                """UPDATE jobs SET state=%s,error_code=%s,available_at=now()+(%s * interval '1 second'),
                   lease_token=NULL,lease_expires_at=NULL,
                   completed_at=CASE WHEN %s THEN now() ELSE NULL END,updated_at=now() WHERE id=%s""",
                ('failed' if terminal else 'retrying', code, delay, terminal, job_id),
            )
            if not terminal:
                await connection.execute(
                    """INSERT INTO outbox_events(id,job_id,event_type,payload,available_at)
                       VALUES (%s,%s,'job.queued',jsonb_build_object('job_id',%s::text),
                         now()+(%s * interval '1 second'))""",
                    (uuid4(), job_id, job_id, delay),
                )
        return True

    async def result_reference(self, owner_id: UUID, job_id: UUID):
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """SELECT result_key,result_version_id,result_expires_at
                   FROM jobs WHERE id=%s AND owner_id=%s AND job_type='answer'
                     AND state='succeeded'""",
                (job_id, owner_id),
            )
            return await cursor.fetchone()

    async def result_sources_current(self, job_id: UUID) -> bool:
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """SELECT count(*) FROM job_documents jd JOIN documents d
                     ON d.id=jd.document_id AND d.owner_id=jd.owner_id
                   JOIN document_versions v ON v.document_id=jd.document_id
                     AND v.id=jd.document_version_id AND v.attempt_id=jd.attempt_id
                   WHERE jd.job_id=%s AND d.state='ready' AND d.deleted_at IS NULL
                     AND d.active_version_id=jd.document_version_id AND v.state='ready'""",
                (job_id,),
            )
            valid = (await cursor.fetchone())[0]
            cursor = await connection.execute(
                "SELECT count(*) FROM job_documents WHERE job_id=%s", (job_id,)
            )
            expected = (await cursor.fetchone())[0]
            return expected > 0 and valid == expected
