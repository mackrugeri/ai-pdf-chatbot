"""Create durable, encrypted answer jobs from owner-authorized ready documents."""

from __future__ import annotations

import hashlib
import json
from uuid import UUID, uuid4

from app.api.errors import APIError
from app.config import Settings
from app.schemas.chat import ChatRequest
from app.schemas.common import JobAccepted
from app.services.embeddings import embedding_identity, index_fingerprint
from app.services.secure_payloads import PayloadCipher
from app.storage.object_store.client import ObjectStoreUnavailable, S3ObjectStore
from app.storage.postgres.chat import ChatRepository, SelectedDocument
from app.storage.postgres.connection import DatabasePool


class ChatJobService:
    def __init__(self, pool: DatabasePool, store: S3ObjectStore,
                 encryption_key: str | None, max_attempts: int, settings: Settings) -> None:
        self._pool = pool
        self._store = store
        self._key = encryption_key
        self._max_attempts = max_attempts
        self._repo = ChatRepository(pool)
        self._settings = settings

    async def submit(self, owner_id: UUID, body: ChatRequest, key: str) -> JobAccepted:
        digest_data = {"question": body.question, "document_ids": sorted(map(str, body.document_ids))}
        request_digest = hashlib.sha256(json.dumps(digest_data, sort_keys=True).encode()).hexdigest()
        key_digest = hashlib.sha256(key.encode()).hexdigest()
        existing = await self._receipt(owner_id, key_digest)
        if existing:
            if existing[0] != request_digest:
                raise APIError(409, "IDEMPOTENCY_CONFLICT", "The key was used for a different question.")
            return JobAccepted(job_id=existing[1])
        selected = await self._repo.ready_documents(owner_id, body.document_ids)
        if len(selected) != len(body.document_ids):
            raise APIError(409, "DOCUMENTS_NOT_READY", "One or more selected documents are unavailable or not ready.")
        expected_fingerprint = index_fingerprint(
            self._settings, embedding_identity(self._settings)
        )
        if any(item.index_fingerprint != expected_fingerprint for item in selected):
            raise APIError(409, "DOCUMENT_INDEX_INCOMPATIBLE", "A selected document uses a different embedding configuration.")
        if self._key is None:
            raise APIError(503, "PAYLOAD_ENCRYPTION_UNAVAILABLE", "Encrypted answer storage is not configured.")
        job_id = uuid4()
        payload_key = f"private/answer-inputs/{owner_id}/{job_id}.enc"
        payload = json.dumps({
            "question": body.question,
            "documents": [_document_payload(item) for item in selected],
        }, separators=(",", ":")).encode()
        encrypted = PayloadCipher(self._key).encrypt(payload, context=f"answer-input:{job_id}")
        try:
            payload_version = await self._store.put_private(payload_key, encrypted)
        except ObjectStoreUnavailable:
            raise APIError(503, "OBJECT_STORAGE_UNAVAILABLE", "Encrypted answer storage is unavailable.", retryable=True) from None
        accepted: JobAccepted | None = None
        async with self._pool.connection() as connection, connection.transaction():
            await connection.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                (f"chat.create:{owner_id}:{key_digest}",),
            )
            cursor = await connection.execute(
                """SELECT request_digest,resource_id FROM idempotency_receipts
                   WHERE owner_id=%s AND operation='chat.create' AND key_digest=%s
                     AND (expires_at IS NULL OR expires_at>now()) FOR UPDATE""",
                (owner_id, key_digest),
            )
            receipt = await cursor.fetchone()
            if receipt:
                if receipt[0].strip() != request_digest:
                    raise APIError(409, "IDEMPOTENCY_CONFLICT", "The key was used for a different question.")
                accepted = JobAccepted(job_id=receipt[1])
            else:
                if not await self._repo.snapshot_is_current(connection, owner_id, selected):
                    raise APIError(409, "DOCUMENT_VERSION_CHANGED", "A selected document changed; refresh and retry.")
                await connection.execute(
                    """INSERT INTO jobs(id,owner_id,job_type,state,payload_key,payload_version_id,max_attempts)
                       VALUES (%s,%s,'answer','queued',%s,%s,%s)""",
                    (job_id, owner_id, payload_key, payload_version, self._max_attempts),
                )
                for item in selected:
                    await connection.execute(
                        """INSERT INTO job_documents
                           (job_id,owner_id,document_id,document_version_id,attempt_id,index_fingerprint,vector_namespace)
                           VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                        (job_id, owner_id, item.document_id, item.version_id, item.attempt_id,
                         item.index_fingerprint, item.vector_namespace),
                    )
                await connection.execute(
                    """INSERT INTO outbox_events(id,job_id,event_type,payload)
                       VALUES (%s,%s,'job.queued',jsonb_build_object('job_id',%s::text))""",
                    (uuid4(), job_id, job_id),
                )
                await connection.execute(
                    """INSERT INTO idempotency_receipts
                       (id,owner_id,operation,key_digest,request_digest,resource_type,resource_id,expires_at)
                       VALUES (%s,%s,'chat.create',%s,%s,'job',%s,now()+interval '24 hours')""",
                    (uuid4(), owner_id, key_digest, request_digest, job_id),
                )
                accepted = JobAccepted(job_id=job_id)
        return accepted

    async def _receipt(self, owner_id: UUID, key_digest: str):
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """SELECT request_digest,resource_id FROM idempotency_receipts
                   WHERE owner_id=%s AND operation='chat.create' AND key_digest=%s
                     AND (expires_at IS NULL OR expires_at>now())""",
                (owner_id, key_digest),
            )
            return await cursor.fetchone()


def _document_payload(item: SelectedDocument) -> dict:
    return {
        "document_id": str(item.document_id),
        "version_id": str(item.version_id),
        "attempt_id": str(item.attempt_id),
        "index_fingerprint": item.index_fingerprint,
        "vector_namespace": item.vector_namespace,
        "filename": item.filename,
    }
