"""Short PostgreSQL transitions for attempt-isolated ingestion jobs."""

from __future__ import annotations

from uuid import UUID, uuid4

from app.storage.postgres.connection import DatabasePool


class IngestionRepository:
    def __init__(self, pool: DatabasePool) -> None:
        self._pool = pool

    async def source(self, owner_id: UUID, document_id: UUID) -> tuple[str, str, str]:
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """SELECT object_key,object_version_id,original_filename FROM documents
                   WHERE id=%s AND owner_id=%s AND state='processing' AND deleted_at IS NULL""",
                (document_id, owner_id),
            )
            row = await cursor.fetchone()
        if row is None or row[1] is None:
            raise RuntimeError("INGESTION_SOURCE_UNAVAILABLE")
        return row[0], row[1], row[2]

    async def begin_version(self, owner_id: UUID, document_id: UUID,
                            attempt_id: UUID, fingerprint: str, namespace: str) -> tuple[UUID, int]:
        version_id = uuid4()
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                "SELECT id FROM documents WHERE id=%s AND owner_id=%s AND state='processing' FOR UPDATE",
                (document_id, owner_id),
            )
            if await cursor.fetchone() is None:
                raise RuntimeError("INGESTION_DOCUMENT_UNAVAILABLE")
            cursor = await connection.execute(
                "SELECT COALESCE(max(version_number),0)+1 FROM document_versions WHERE document_id=%s",
                (document_id,),
            )
            version_number = (await cursor.fetchone())[0]
            await connection.execute(
                """INSERT INTO document_versions
                   (id,document_id,version_number,attempt_id,state,index_fingerprint,vector_namespace)
                   VALUES (%s,%s,%s,%s,'indexing',%s,%s)""",
                (version_id, document_id, version_number, attempt_id, fingerprint, namespace),
            )
        return version_id, version_number

    async def succeed(self, job_id: UUID, lease_token: UUID, document_id: UUID,
                      version_id: UUID, namespace: str, pages: int, textless: int,
                      characters: int, chunks: int) -> bool:
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                "SELECT state,lease_token FROM jobs WHERE id=%s FOR UPDATE",
                (job_id,),
            )
            job = await cursor.fetchone()
            if job is None or job[0] != "running" or job[1] != lease_token:
                await connection.execute(
                    "UPDATE document_versions SET state='superseded' WHERE id=%s AND state='indexing'",
                    (version_id,),
                )
                return False
            cursor = await connection.execute(
                "SELECT state FROM documents WHERE id=%s FOR UPDATE",
                (document_id,),
            )
            document = await cursor.fetchone()
            if document is None or document[0] != "processing":
                await connection.execute(
                    "UPDATE document_versions SET state='superseded' WHERE id=%s AND state='indexing'",
                    (version_id,),
                )
                await connection.execute(
                    """UPDATE jobs SET state='cancelled',lease_token=NULL,lease_expires_at=NULL,
                       completed_at=now(),updated_at=now() WHERE id=%s AND state='running'""",
                    (job_id,),
                )
                return False
            await connection.execute(
                """UPDATE document_versions SET state='superseded'
                   WHERE id=(SELECT active_version_id FROM documents WHERE id=%s)
                     AND state='ready'""",
                (document_id,),
            )
            cursor = await connection.execute(
                """UPDATE document_versions SET state='ready',ready_at=now(),
                   vector_namespace=%s WHERE id=%s AND state='indexing' RETURNING id""",
                (namespace, version_id),
            )
            if await cursor.fetchone() is None:
                raise RuntimeError("INGESTION_VERSION_NOT_INDEXING")
            await connection.execute(
                """UPDATE documents SET state='ready',active_version_id=%s,page_count=%s,
                   textless_page_count=%s,extracted_character_count=%s,chunk_count=%s,updated_at=now()
                   WHERE id=%s AND state='processing'""",
                (version_id, pages, textless, characters, chunks, document_id),
            )
            await connection.execute(
                """UPDATE jobs SET state='succeeded',error_code=NULL,progress_current=progress_total,
                   lease_token=NULL,lease_expires_at=NULL,heartbeat_at=now(),
                   completed_at=now(),updated_at=now() WHERE id=%s""",
                (job_id,),
            )
        return True

    async def fail(self, job_id: UUID, lease_token: UUID, document_id: UUID,
                   version_id: UUID | None, code: str, max_attempts: int, permanent: bool) -> bool:
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                """SELECT state,lease_token,attempt_count FROM jobs WHERE id=%s FOR UPDATE""",
                (job_id,),
            )
            job = await cursor.fetchone()
            if job is None or job[0] != "running" or job[1] != lease_token:
                if version_id:
                    await connection.execute(
                        "UPDATE document_versions SET state='superseded' WHERE id=%s AND state='indexing'",
                        (version_id,),
                    )
                return False
            terminal = permanent or job[2] >= max_attempts
            delay = min(300, 2 ** min(job[2], 8))
            if version_id:
                await connection.execute(
                    "UPDATE document_versions SET state='failed' WHERE id=%s AND state='indexing'",
                    (version_id,),
                )
            await connection.execute(
                """UPDATE jobs SET state=%s,error_code=%s,available_at=now()+(%s * interval '1 second'),
                   lease_token=NULL,lease_expires_at=NULL,completed_at=CASE WHEN %s THEN now() ELSE NULL END,
                   updated_at=now() WHERE id=%s""",
                ('failed' if terminal else 'retrying', code, delay, terminal, job_id),
            )
            await connection.execute(
                "UPDATE documents SET state=%s,updated_at=now() WHERE id=%s AND state='processing'",
                ('failed' if terminal else 'queued', document_id),
            )
            if not terminal:
                await connection.execute(
                    """INSERT INTO outbox_events(id,job_id,event_type,payload,available_at)
                       VALUES (%s,%s,'job.queued',jsonb_build_object('job_id',%s::text),
                         now()+(%s * interval '1 second'))""",
                    (uuid4(), job_id, job_id, delay),
                )
        return True
