"""Durable, idempotent retries for failed PDF ingestion jobs."""

from __future__ import annotations

import hashlib
import json
from uuid import UUID, uuid4

from app.api.errors import APIError
from app.storage.postgres.connection import DatabasePool


class IngestionRetryService:
    def __init__(self, pool: DatabasePool, max_attempts: int = 3) -> None:
        self._pool = pool
        self._max_attempts = max_attempts

    async def retry(self, owner_id: UUID, document_id: UUID, key: str) -> UUID:
        key_digest = hashlib.sha256(key.encode()).hexdigest()
        request_digest = hashlib.sha256(
            json.dumps({"document_id": str(document_id)}, separators=(",", ":")).encode()
        ).hexdigest()
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                """SELECT request_digest,resource_id FROM idempotency_receipts
                   WHERE owner_id=%s AND operation='documents.retry-ingestion'
                     AND key_digest=%s AND (expires_at IS NULL OR expires_at>now())""",
                (owner_id, key_digest),
            )
            receipt = await cursor.fetchone()
            if receipt:
                if receipt[0].strip() != request_digest:
                    raise APIError(409, "IDEMPOTENCY_CONFLICT", "The idempotency key was used for a different request.")
                return receipt[1]

            cursor = await connection.execute(
                """SELECT state,object_key,object_version_id
                   FROM documents WHERE id=%s AND owner_id=%s AND deleted_at IS NULL
                   FOR UPDATE""",
                (document_id, owner_id),
            )
            document = await cursor.fetchone()
            if document is None:
                raise APIError(404, "DOCUMENT_NOT_FOUND", "Document was not found.")
            # A concurrent identical request may have committed while this call
            # waited for the document row lock; return its original job ID.
            cursor = await connection.execute(
                """SELECT request_digest,resource_id FROM idempotency_receipts
                   WHERE owner_id=%s AND operation='documents.retry-ingestion'
                     AND key_digest=%s AND (expires_at IS NULL OR expires_at>now())""",
                (owner_id, key_digest),
            )
            receipt = await cursor.fetchone()
            if receipt:
                if receipt[0].strip() != request_digest:
                    raise APIError(409, "IDEMPOTENCY_CONFLICT", "The idempotency key was used for a different request.")
                return receipt[1]
            if document[0] != "failed":
                raise APIError(409, "DOCUMENT_NOT_RETRYABLE", "Only failed documents can be retried.")
            if not document[1] or not document[2]:
                raise APIError(409, "DOCUMENT_SOURCE_UNAVAILABLE", "The verified PDF source is unavailable.")

            job_id = uuid4()
            await connection.execute(
                """INSERT INTO jobs (id,owner_id,document_id,job_type,state,max_attempts)
                   VALUES (%s,%s,%s,'ingestion','queued',%s)""",
                (job_id, owner_id, document_id, self._max_attempts),
            )
            await connection.execute(
                """INSERT INTO outbox_events (id,job_id,event_type,payload)
                   VALUES (%s,%s,'job.queued',
                     jsonb_build_object('job_id',%s::text,'document_id',%s::text))""",
                (uuid4(), job_id, job_id, document_id),
            )
            await connection.execute(
                """UPDATE documents SET state='queued',updated_at=now()
                   WHERE id=%s AND owner_id=%s AND state='failed'""",
                (document_id, owner_id),
            )
            await connection.execute(
                """INSERT INTO idempotency_receipts
                   (id,owner_id,operation,key_digest,request_digest,resource_type,resource_id,expires_at)
                   VALUES (%s,%s,'documents.retry-ingestion',%s,%s,'job',%s,now()+interval '24 hours')""",
                (uuid4(), owner_id, key_digest, request_digest, job_id),
            )
            return job_id
