"""Journal-first document deletion request and bounded cleanup worker."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from uuid import NAMESPACE_URL, UUID, uuid5

from app.api.errors import APIError
from app.storage.chroma.client import ChromaClient, ChromaUnavailable
from app.storage.object_store.client import ObjectStoreUnavailable, S3ObjectStore
from app.storage.object_store.journal import DeletionIntent, S3DeletionJournal
from app.storage.postgres.connection import DatabasePool
from app.storage.postgres.deletions import DeletionRepository

logger = logging.getLogger(__name__)


class DocumentDeletionService:
    def __init__(self, pool: DatabasePool, store: S3ObjectStore, vectors: ChromaClient,
                 journal: S3DeletionJournal) -> None:
        self._pool = pool
        self._store = store
        self._vectors = vectors
        self._journal = journal
        self._deletions = DeletionRepository(pool)

    async def request(self, owner_id: UUID, document_id: UUID, key: str) -> UUID:
        key_digest = hashlib.sha256(key.encode()).hexdigest()
        request_digest = hashlib.sha256(
            json.dumps({"document_id": str(document_id)}, separators=(",", ":")).encode()
        ).hexdigest()
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """SELECT request_digest,resource_id FROM idempotency_receipts
                   WHERE owner_id=%s AND operation='documents.delete' AND key_digest=%s
                     AND (expires_at IS NULL OR expires_at>now())""",
                (owner_id, key_digest),
            )
            receipt = await cursor.fetchone()
            if receipt:
                if receipt[0].strip() != request_digest:
                    raise APIError(409, "IDEMPOTENCY_CONFLICT", "The idempotency key was used for a different request.")
                return receipt[1]
            cursor = await connection.execute(
                """SELECT state FROM documents
                   WHERE id=%s AND owner_id=%s AND deleted_at IS NULL""",
                (document_id, owner_id),
            )
            document = await cursor.fetchone()
        if document is None:
            raise APIError(404, "DOCUMENT_NOT_FOUND", "Document was not found.")
        if document[0] == "deleting":
            raise APIError(409, "DOCUMENT_DELETION_PENDING", "Document deletion is already in progress.")

        operation_id = uuid5(
            NAMESPACE_URL, f"ai-pdf-chatbot:delete:{owner_id}:{key_digest}"
        )
        intent = DeletionIntent(owner_id, document_id, operation_id)
        entry_id = await self._journal.append_intent(intent)
        if len(entry_id) > 512:
            raise ObjectStoreUnavailable("Deletion journal version reference is too long")
        return await self._deletions.begin(
            owner_id, document_id, operation_id, entry_id, key_digest, request_digest
        )

    async def run_once(self) -> bool:
        lease = await self._deletions.claim()
        if lease is None:
            return False
        intent = DeletionIntent(lease.owner_id, lease.document_id, lease.operation_id)
        try:
            if not await self._journal.verify_intent(lease.journal_entry_id, intent):
                await self._deletions.block(lease)
                logger.error("Deletion blocked by unverifiable journal job_id=%s", lease.job_id)
                return True
            resources = await self._deletions.resources(lease)
            for key, version in resources.object_versions:
                await self._store.delete_version(key, version)
            for fingerprint, attempt_id in resources.vector_attempts:
                await asyncio.to_thread(
                    self._vectors.delete_attempt,
                    fingerprint,
                    str(lease.owner_id),
                    str(lease.document_id),
                    str(attempt_id),
                )
            await self._deletions.complete(lease)
            return True
        except (ObjectStoreUnavailable, ChromaUnavailable):
            await self._deletions.release(lease)
            logger.warning("Document deletion cleanup deferred job_id=%s", lease.job_id)
            return True
