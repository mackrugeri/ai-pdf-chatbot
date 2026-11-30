"""Secure upload session and immutable PDF acceptance workflow."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from psycopg import Error as PsycopgError

from app.api.errors import APIError
from app.schemas.documents import UploadCompleted, UploadCreated, UploadRequest
from app.storage.object_store.client import ObjectStoreUnavailable, S3ObjectStore
from app.storage.postgres.connection import DatabasePool

MAX_PDF_BYTES = 20 * 1024 * 1024


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _request_digest(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class UploadService:
    def __init__(self, pool: DatabasePool, store: S3ObjectStore, signed_ttl: int,
                 max_attempts: int = 3) -> None:
        self._pool = pool
        self._store = store
        self._signed_ttl = signed_ttl
        self._max_attempts = max_attempts

    async def initiate(self, owner_id: UUID, body: UploadRequest, key: str) -> UploadCreated:
        request_hash = _request_digest(body.model_dump(mode="json"))
        key_hash = _digest(key)
        now = datetime.now(UTC)
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                """SELECT request_digest, resource_id FROM idempotency_receipts
                   WHERE owner_id=%s AND operation='uploads.create' AND key_digest=%s
                   AND (expires_at IS NULL OR expires_at > now())""",
                (owner_id, key_hash),
            )
            receipt = await cursor.fetchone()
            if receipt:
                if receipt[0].strip() != request_hash:
                    raise APIError(409, "IDEMPOTENCY_CONFLICT", "The idempotency key was used for a different request.")
                cursor = await connection.execute(
                    """SELECT id, document_id, staging_key, expires_at, state
                       FROM upload_sessions WHERE id=%s AND owner_id=%s""",
                    (receipt[1], owner_id),
                )
                session = await cursor.fetchone()
                if session is None or session[4] != "awaiting_upload" or session[3] <= now:
                    raise APIError(409, "UPLOAD_SESSION_EXPIRED", "This upload session has expired.")
                upload_id, document_id, staging_key, expires_at, _ = session
            else:
                upload_id, document_id = uuid4(), uuid4()
                staging_key = f"staging/{owner_id}/{upload_id}"
                expires_at = now + timedelta(seconds=self._signed_ttl + 900)
                await connection.execute(
                    """INSERT INTO upload_sessions
                       (id, document_id, owner_id, original_filename, expected_size_bytes,
                        staging_key, state, expires_at)
                       VALUES (%s,%s,%s,%s,%s,%s,'awaiting_upload',%s)""",
                    (upload_id, document_id, owner_id, body.filename, body.size_bytes, staging_key, expires_at),
                )
                await connection.execute(
                    """INSERT INTO idempotency_receipts
                       (id, owner_id, operation, key_digest, request_digest, resource_type, resource_id, expires_at)
                       VALUES (%s,%s,'uploads.create',%s,%s,'document',%s,%s)""",
                    (uuid4(), owner_id, key_hash, request_hash, upload_id, expires_at),
                )
        try:
            url = await self._store.presign_put(staging_key)
        except ObjectStoreUnavailable:
            raise APIError(503, "OBJECT_STORAGE_UNAVAILABLE", "File storage is temporarily unavailable.", retryable=True) from None
        return UploadCreated(upload_id=upload_id, document_id=document_id, upload_url=url, expires_at=min(expires_at, now + timedelta(seconds=self._signed_ttl)))

    async def complete(self, owner_id: UUID, upload_id: UUID, key: str) -> UploadCompleted:
        key_hash = _digest(key)
        request_hash = _request_digest({"upload_id": str(upload_id)})
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """SELECT request_digest, resource_id FROM idempotency_receipts
                   WHERE owner_id=%s AND operation='uploads.complete' AND key_digest=%s
                   AND (expires_at IS NULL OR expires_at > now())""",
                (owner_id, key_hash),
            )
            receipt = await cursor.fetchone()
            if receipt:
                if receipt[0].strip() != request_hash or receipt[1] != upload_id:
                    raise APIError(409, "IDEMPOTENCY_CONFLICT", "The idempotency key was used for a different request.")
                return await self._completion_result(connection, owner_id, upload_id)
            cursor = await connection.execute(
                """SELECT document_id, original_filename, expected_size_bytes, staging_key,
                          state, expires_at
                   FROM upload_sessions WHERE id=%s AND owner_id=%s""",
                (upload_id, owner_id),
            )
            session = await cursor.fetchone()
        if session is None:
            raise APIError(404, "UPLOAD_NOT_FOUND", "Upload session was not found.")
        document_id, filename, expected_size, staging_key, state, expires_at = session
        if state != "awaiting_upload" or expires_at <= datetime.now(UTC):
            raise APIError(409, "UPLOAD_SESSION_UNAVAILABLE", "Upload session is no longer available.")
        try:
            uploaded = await self._store.inspect_upload(staging_key)
            if uploaded.size_bytes != expected_size:
                raise APIError(422, "UPLOAD_SIZE_MISMATCH", "Uploaded file size does not match the request.")
            data = await self._store.read_version(staging_key, uploaded.version_id, MAX_PDF_BYTES)
            if len(data) < 5 or not data.startswith(b"%PDF-"):
                raise APIError(422, "INVALID_PDF", "The uploaded file is not a valid PDF.")
            sha256 = hashlib.sha256(data).hexdigest()
            target_key = f"documents/{owner_id}/{document_id}/{sha256}.pdf"
            final_version = await self._store.promote_version(staging_key, uploaded.version_id, target_key)
        except ObjectStoreUnavailable:
            raise APIError(503, "OBJECT_STORAGE_UNAVAILABLE", "File storage could not verify the upload.", retryable=True) from None
        return await self._persist_completion(
            owner_id, upload_id, document_id, filename, expected_size, staging_key,
            uploaded.version_id, sha256, target_key, final_version, key_hash, request_hash,
        )

    async def _completion_result(self, connection, owner_id: UUID, upload_id: UUID) -> UploadCompleted:
        cursor = await connection.execute(
            """SELECT document_id, state FROM upload_sessions WHERE id=%s AND owner_id=%s""",
            (upload_id, owner_id),
        )
        session = await cursor.fetchone()
        if session is None:
            raise APIError(404, "UPLOAD_NOT_FOUND", "Upload session was not found.")
        document_id, state = session
        if state == "duplicate":
            cursor = await connection.execute(
                "SELECT id FROM documents WHERE owner_id=%s AND sha256=(SELECT sha256 FROM upload_sessions WHERE id=%s) AND deleted_at IS NULL",
                (owner_id, upload_id),
            )
            duplicate = await cursor.fetchone()
            return UploadCompleted(document_id=duplicate[0] if duplicate else document_id, duplicate=True)
        if state != "completed":
            raise APIError(409, "UPLOAD_NOT_COMPLETED", "Upload completion is not available.")
        cursor = await connection.execute(
            "SELECT id FROM jobs WHERE owner_id=%s AND document_id=%s AND job_type='ingestion' ORDER BY created_at DESC LIMIT 1",
            (owner_id, document_id),
        )
        job = await cursor.fetchone()
        return UploadCompleted(document_id=document_id, job_id=job[0] if job else None)

    async def _persist_completion(self, owner_id, upload_id, document_id, filename,
        expected_size, staging_key, source_version, sha256, target_key, final_version, key_hash, request_hash):
        job_id = uuid4()
        try:
            async with self._pool.connection() as connection, connection.transaction():
                cursor = await connection.execute(
                    "SELECT state, document_id FROM upload_sessions WHERE id=%s AND owner_id=%s FOR UPDATE",
                    (upload_id, owner_id),
                )
                row = await cursor.fetchone()
                if row is None:
                    raise APIError(404, "UPLOAD_NOT_FOUND", "Upload session was not found.")
                if row[0] != "awaiting_upload":
                    return await self._completion_result(connection, owner_id, upload_id)
                await connection.execute(
                    """INSERT INTO idempotency_receipts
                       (id,owner_id,operation,key_digest,request_digest,resource_type,resource_id)
                       VALUES (%s,%s,'uploads.complete',%s,%s,'document',%s)
                       ON CONFLICT (owner_id,operation,key_digest) DO NOTHING""",
                    (uuid4(), owner_id, key_hash, request_hash, upload_id),
                )
                cursor = await connection.execute(
                    """SELECT request_digest,resource_id FROM idempotency_receipts
                       WHERE owner_id=%s AND operation='uploads.complete' AND key_digest=%s""",
                    (owner_id, key_hash),
                )
                receipt = await cursor.fetchone()
                if receipt[0].strip() != request_hash or receipt[1] != upload_id:
                    raise APIError(409, "IDEMPOTENCY_CONFLICT", "The idempotency key was used for a different request.")
                cursor = await connection.execute(
                    "SELECT id FROM documents WHERE owner_id=%s AND sha256=%s AND deleted_at IS NULL",
                    (owner_id, sha256),
                )
                existing = await cursor.fetchone()
                if existing:
                    await connection.execute(
                        "UPDATE upload_sessions SET state='duplicate', staging_version_id=%s, sha256=%s, updated_at=now() WHERE id=%s",
                        (source_version, sha256, upload_id),
                    )
                    return UploadCompleted(document_id=existing[0], duplicate=True)
                await connection.execute(
                    """INSERT INTO documents
                       (id,owner_id,original_filename,size_bytes,sha256,object_key,object_version_id,state)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,'queued')""",
                    (document_id, owner_id, filename, expected_size, sha256, target_key, final_version),
                )
                await connection.execute(
                    """INSERT INTO jobs (id,owner_id,document_id,job_type,state,max_attempts)
                       VALUES (%s,%s,%s,'ingestion','queued',%s)""",
                    (job_id, owner_id, document_id, self._max_attempts),
                )
                await connection.execute(
                    """INSERT INTO outbox_events (id,job_id,event_type,payload)
                       VALUES (%s,%s,'job.queued',jsonb_build_object('job_id',%s::text,'document_id',%s::text))""",
                    (uuid4(), job_id, job_id, document_id),
                )
                await connection.execute(
                    "UPDATE upload_sessions SET state='completed', staging_version_id=%s, sha256=%s, updated_at=now() WHERE id=%s",
                    (source_version, sha256, upload_id),
                )
            return UploadCompleted(document_id=document_id, job_id=job_id)
        except PsycopgError as exc:
            # A hash collision race is resolved by a subsequent idempotent retry.
            raise APIError(503, "DATABASE_UNAVAILABLE", "Upload could not be finalized. Retry completion safely.", retryable=True) from exc
