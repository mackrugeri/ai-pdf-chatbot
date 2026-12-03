"""Database-side tombstones and fenced cleanup work for document deletion."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID, uuid4

from app.api.errors import APIError
from app.storage.postgres.connection import DatabasePool


@dataclass(frozen=True)
class DeletionLease:
    job_id: UUID
    owner_id: UUID
    document_id: UUID
    operation_id: UUID
    journal_entry_id: str
    lease_token: UUID


@dataclass(frozen=True)
class DeletionResources:
    object_versions: tuple[tuple[str, str], ...]
    vector_attempts: tuple[tuple[str, UUID], ...]


class DeletionRepository:
    def __init__(self, pool: DatabasePool) -> None:
        self._pool = pool

    async def begin(self, owner_id: UUID, document_id: UUID, operation_id: UUID,
                    journal_entry_id: str, key_digest: str, request_digest: str) -> UUID:
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                """SELECT request_digest,resource_id FROM idempotency_receipts
                   WHERE owner_id=%s AND operation='documents.delete'
                     AND key_digest=%s AND (expires_at IS NULL OR expires_at>now())""",
                (owner_id, key_digest),
            )
            receipt = await cursor.fetchone()
            if receipt:
                if receipt[0].strip() != request_digest:
                    raise APIError(409, "IDEMPOTENCY_CONFLICT", "The idempotency key was used for a different request.")
                return receipt[1]

            # Worker transitions lock the job before the document. Preserve the
            # same order here so cancellation cannot deadlock ingestion commit.
            cursor = await connection.execute(
                """SELECT id FROM jobs WHERE owner_id=%s AND job_type='ingestion'
                     AND document_id=%s AND state IN ('queued','retrying','running','cancelling')
                   ORDER BY id FOR UPDATE""",
                (owner_id, document_id),
            )
            await cursor.fetchall()
            cursor = await connection.execute(
                """SELECT j.id FROM jobs j WHERE j.job_type='answer'
                     AND j.state IN ('queued','retrying','running','cancelling')
                     AND j.id IN (SELECT job_id FROM job_documents
                                  WHERE owner_id=%s AND document_id=%s)
                   ORDER BY j.id FOR UPDATE""",
                (owner_id, document_id),
            )
            await cursor.fetchall()

            cursor = await connection.execute(
                """SELECT state FROM documents
                   WHERE id=%s AND owner_id=%s AND deleted_at IS NULL FOR UPDATE""",
                (document_id, owner_id),
            )
            document = await cursor.fetchone()
            if document is None:
                raise APIError(404, "DOCUMENT_NOT_FOUND", "Document was not found.")
            if document[0] == "deleting":
                raise APIError(409, "DOCUMENT_DELETION_PENDING", "Document deletion is already in progress.")

            await connection.execute(
                """INSERT INTO jobs (id,owner_id,document_id,job_type,state,max_attempts)
                   VALUES (%s,%s,%s,'cleanup','queued',20)""",
                (operation_id, owner_id, document_id),
            )
            await connection.execute(
                """INSERT INTO deletion_tombstones
                   (id,owner_id,document_id,operation_id,journal_entry_id,state)
                   VALUES (%s,%s,%s,%s,%s,'accepted')""",
                (uuid4(), owner_id, document_id, operation_id, journal_entry_id),
            )
            await connection.execute(
                """UPDATE documents SET state='deleting',updated_at=now()
                   WHERE id=%s AND owner_id=%s AND deleted_at IS NULL""",
                (document_id, owner_id),
            )
            await connection.execute(
                """UPDATE jobs SET state='cancelled',error_code='DOCUMENT_DELETED',
                     lease_token=NULL,lease_expires_at=NULL,completed_at=now(),updated_at=now()
                   WHERE owner_id=%s AND job_type='ingestion' AND document_id=%s
                     AND state IN ('queued','retrying','running','cancelling')""",
                (owner_id, document_id),
            )
            await connection.execute(
                """UPDATE jobs SET state='cancelled',error_code='DOCUMENT_DELETED',
                     lease_token=NULL,lease_expires_at=NULL,completed_at=now(),updated_at=now()
                   WHERE job_type='answer' AND state IN ('queued','retrying','running','cancelling')
                     AND id IN (SELECT job_id FROM job_documents
                                WHERE owner_id=%s AND document_id=%s)""",
                (owner_id, document_id),
            )
            await connection.execute(
                """INSERT INTO idempotency_receipts
                   (id,owner_id,operation,key_digest,request_digest,resource_type,resource_id,expires_at)
                   VALUES (%s,%s,'documents.delete',%s,%s,'deletion',%s,now()+interval '24 hours')""",
                (uuid4(), owner_id, key_digest, request_digest, operation_id),
            )
            return operation_id

    async def claim(self, lease_seconds: int = 600) -> DeletionLease | None:
        token = uuid4()
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                """SELECT t.operation_id,t.owner_id,t.document_id,t.journal_entry_id,
                          j.attempt_count
                   FROM deletion_tombstones t JOIN jobs j ON j.id=t.operation_id
                     AND j.owner_id=t.owner_id
                   WHERE t.state IN ('accepted','cleaning')
                     AND (t.lease_expires_at IS NULL OR t.lease_expires_at<=now())
                     AND j.available_at<=now() AND j.state IN ('queued','retrying','running')
                   ORDER BY t.requested_at,t.id LIMIT 1 FOR UPDATE OF t,j SKIP LOCKED"""
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            job_id, owner_id, document_id, journal_entry_id, _attempts = row
            await connection.execute(
                """UPDATE deletion_tombstones SET state='cleaning',lease_token=%s,
                     lease_expires_at=now()+(%s * interval '1 second')
                   WHERE operation_id=%s""",
                (token, lease_seconds, job_id),
            )
            await connection.execute(
                """UPDATE jobs SET state='running',lease_token=%s,
                     lease_expires_at=now()+(%s * interval '1 second'),
                     attempt_count=attempt_count+1,started_at=COALESCE(started_at,now()),
                     updated_at=now() WHERE id=%s""",
                (token, lease_seconds, job_id),
            )
        return DeletionLease(job_id, owner_id, document_id, job_id, journal_entry_id, token)

    async def resources(self, lease: DeletionLease) -> DeletionResources:
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """SELECT object_key,object_version_id FROM documents
                   WHERE id=%s AND owner_id=%s AND state='deleting'""",
                (lease.document_id, lease.owner_id),
            )
            document = await cursor.fetchone()
            if document is None:
                raise RuntimeError("DELETION_DOCUMENT_UNAVAILABLE")
            objects: set[tuple[str, str]] = set()
            if document[0] and document[1]:
                objects.add((document[0], document[1]))
            cursor = await connection.execute(
                """SELECT staging_key,staging_version_id FROM upload_sessions
                   WHERE document_id=%s AND owner_id=%s AND staging_version_id IS NOT NULL""",
                (lease.document_id, lease.owner_id),
            )
            objects.update((key, version) for key, version in await cursor.fetchall())
            cursor = await connection.execute(
                """SELECT j.payload_key,j.payload_version_id,j.result_key,j.result_version_id
                   FROM jobs j JOIN job_documents jd ON jd.job_id=j.id
                   WHERE jd.owner_id=%s AND jd.document_id=%s AND j.job_type='answer'""",
                (lease.owner_id, lease.document_id),
            )
            for payload_key, payload_version, result_key, result_version in await cursor.fetchall():
                if payload_key and payload_version:
                    objects.add((payload_key, payload_version))
                if result_key and result_version:
                    objects.add((result_key, result_version))
            cursor = await connection.execute(
                """SELECT index_fingerprint,attempt_id FROM document_versions
                   WHERE document_id=%s""",
                (lease.document_id,),
            )
            attempts = tuple((fingerprint.strip(), attempt_id) for fingerprint, attempt_id in await cursor.fetchall())
        return DeletionResources(tuple(objects), attempts)

    async def release(self, lease: DeletionLease) -> None:
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                """SELECT j.attempt_count FROM deletion_tombstones t JOIN jobs j
                     ON j.id=t.operation_id AND j.owner_id=t.owner_id
                   WHERE t.operation_id=%s AND t.lease_token=%s AND j.lease_token=%s
                   FOR UPDATE OF t,j""",
                (lease.job_id, lease.lease_token, lease.lease_token),
            )
            row = await cursor.fetchone()
            if row is None:
                return
            delay = min(300, 2 ** min(row[0], 8))
            await connection.execute(
                """UPDATE deletion_tombstones SET state='accepted',lease_token=NULL,
                     lease_expires_at=NULL WHERE operation_id=%s AND lease_token=%s""",
                (lease.job_id, lease.lease_token),
            )
            await connection.execute(
                """UPDATE jobs SET state='retrying',error_code='DELETION_CLEANUP_RETRY',
                     lease_token=NULL,lease_expires_at=NULL,
                     available_at=now()+(%s * interval '1 second'),updated_at=now()
                   WHERE id=%s AND lease_token=%s""",
                (delay, lease.job_id, lease.lease_token),
            )

    async def block(self, lease: DeletionLease) -> None:
        async with self._pool.connection() as connection, connection.transaction():
            await connection.execute(
                """UPDATE deletion_tombstones SET state='blocked',lease_token=NULL,
                     lease_expires_at=NULL WHERE operation_id=%s AND lease_token=%s""",
                (lease.job_id, lease.lease_token),
            )
            await connection.execute(
                """UPDATE jobs SET state='failed',error_code='DELETION_JOURNAL_UNVERIFIED',
                     lease_token=NULL,lease_expires_at=NULL,completed_at=now(),updated_at=now()
                   WHERE id=%s AND lease_token=%s""",
                (lease.job_id, lease.lease_token),
            )

    async def complete(self, lease: DeletionLease) -> bool:
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                """SELECT j.state FROM deletion_tombstones t JOIN jobs j
                     ON j.id=t.operation_id AND j.owner_id=t.owner_id
                   WHERE t.operation_id=%s AND t.lease_token=%s AND j.lease_token=%s
                   FOR UPDATE OF t,j""",
                (lease.job_id, lease.lease_token, lease.lease_token),
            )
            if await cursor.fetchone() is None:
                return False
            await connection.execute(
                "UPDATE document_versions SET state='deleted' WHERE document_id=%s AND state<>'deleted'",
                (lease.document_id,),
            )
            await connection.execute(
                """UPDATE upload_sessions SET state='expired',original_filename='[deleted]',
                     expected_size_bytes=1,staging_key='deleted/'||id::text,
                     staging_version_id=NULL,sha256=NULL,updated_at=now()
                   WHERE document_id=%s AND owner_id=%s""",
                (lease.document_id, lease.owner_id),
            )
            await connection.execute(
                """UPDATE jobs SET payload_key=NULL,payload_version_id=NULL,
                     result_key=NULL,result_version_id=NULL,
                     result_expires_at=CASE WHEN job_type='answer' THEN now() ELSE result_expires_at END,
                     result_cleanup_lease_token=NULL,result_cleanup_lease_expires_at=NULL
                   WHERE id IN (SELECT job_id FROM job_documents WHERE document_id=%s)
                     AND job_type='answer'""",
                (lease.document_id,),
            )
            await connection.execute(
                """UPDATE documents SET state='deleted',deleted_at=now(),active_version_id=NULL,
                     original_filename='[deleted]',size_bytes=1,sha256=repeat('0',64),
                     object_key='deleted/'||id::text,object_version_id=NULL,page_count=NULL,
                     textless_page_count=0,extracted_character_count=0,chunk_count=0,updated_at=now()
                   WHERE id=%s AND owner_id=%s AND state='deleting'""",
                (lease.document_id, lease.owner_id),
            )
            await connection.execute(
                """UPDATE deletion_tombstones SET state='complete',completed_at=now(),
                     lease_token=NULL,lease_expires_at=NULL WHERE operation_id=%s AND lease_token=%s""",
                (lease.job_id, lease.lease_token),
            )
            await connection.execute(
                """UPDATE jobs SET state='succeeded',error_code=NULL,lease_token=NULL,
                     lease_expires_at=NULL,completed_at=now(),updated_at=now() WHERE id=%s""",
                (lease.job_id,),
            )
            await connection.execute(
                """INSERT INTO audit_events(owner_id,action,target_type,target_id,metadata)
                   VALUES (%s,'document.deleted','document',%s,jsonb_build_object('operation_id',%s::text))""",
                (lease.owner_id, lease.document_id, lease.operation_id),
            )
        return True
