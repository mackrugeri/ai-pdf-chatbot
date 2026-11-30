"""Attempt-isolated PDF extraction, embedding, vector writes, and publication."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from uuid import UUID

from app.config import Settings
from app.services.chunking import TextChunk, chunk_document
from app.services.embeddings import EmbeddingProvider, EmbeddingProviderError
from app.services.extraction import PermanentIngestionError, extract_pdf
from app.storage.chroma.client import ChromaClient, ChromaUnavailable
from app.storage.object_store.client import ObjectStoreUnavailable, S3ObjectStore
from app.storage.postgres.connection import DatabasePool
from app.storage.postgres.ingestion import IngestionRepository
from app.storage.postgres.jobs import JobRepository

logger = logging.getLogger(__name__)
MAX_PDF_BYTES = 20 * 1024 * 1024


class LeaseLost(Exception):
    """This execution no longer owns the durable job lease."""


class IngestionService:
    def __init__(self, settings: Settings, pool: DatabasePool,
                 object_store: S3ObjectStore, vectors: ChromaClient) -> None:
        self._settings = settings
        self._jobs = JobRepository(pool)
        self._repository = IngestionRepository(pool)
        self._objects = object_store
        self._vectors = vectors
        self._embeddings = EmbeddingProvider(settings, settings.ingestion_embedding_batch_size)

    def _fingerprint(self) -> str:
        identity = {
            "embedding": self._embeddings.identity,
            "chunk_characters": self._settings.ingestion_chunk_characters,
            "chunk_overlap": self._settings.ingestion_chunk_overlap_characters,
            "format": "page-aware-v1",
        }
        raw = json.dumps(identity, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()

    async def process(self, job_id: UUID) -> bool:
        lease = await self._jobs.claim_ingestion(job_id, self._settings.job_lease_seconds)
        if lease is None:
            return False
        logger.info("Ingestion started job_id=%s attempt=%d", job_id, lease.attempt_count)
        version_id: UUID | None = None
        namespace = ""
        completed = False
        code = "INGESTION_FAILED"
        permanent = False
        try:
            object_key, object_version, filename = await self._repository.source(
                lease.owner_id, lease.document_id
            )
            fingerprint = self._fingerprint()
            namespace = self._vectors.collection_name(fingerprint)
            version_id, _version_number = await self._repository.begin_version(
                lease.owner_id, lease.document_id, lease.lease_token, fingerprint, namespace
            )
            pdf_bytes = await self._objects.read_version(
                object_key, object_version, MAX_PDF_BYTES
            )
            extracted = await asyncio.to_thread(
                extract_pdf, pdf_bytes, self._settings.ingestion_max_pages
            )
            chunks = await asyncio.to_thread(
                chunk_document,
                extracted,
                self._settings.ingestion_chunk_characters,
                self._settings.ingestion_chunk_overlap_characters,
            )
            total_progress = len(chunks) + 2
            if not await self._jobs.set_progress(job_id, lease.lease_token, 1, total_progress):
                raise LeaseLost
            for offset in range(0, len(chunks), self._settings.ingestion_embedding_batch_size):
                batch = list(chunks[offset : offset + self._settings.ingestion_embedding_batch_size])
                vectors = await self._embeddings.embed([chunk.text for chunk in batch])
                ids, metadata = _vector_records(
                    batch, vectors, lease.owner_id, lease.document_id,
                    version_id, lease.lease_token, filename, fingerprint,
                )
                await asyncio.to_thread(
                    self._vectors.upsert_batch,
                    fingerprint,
                    ids,
                    vectors,
                    [chunk.text for chunk in batch],
                    metadata,
                )
                progress = offset + len(batch) + 1
                if not await self._jobs.set_progress(
                    job_id, lease.lease_token, progress, total_progress
                ):
                    raise LeaseLost
            stored_count = await asyncio.to_thread(
                self._vectors.count_attempt,
                fingerprint,
                str(lease.owner_id),
                str(lease.document_id),
                str(lease.lease_token),
            )
            if stored_count != len(chunks):
                raise ChromaUnavailable("Chroma count did not match the indexed chunk count")
            completed = await self._repository.succeed(
                job_id, lease.lease_token, lease.document_id, version_id, namespace,
                extracted.page_count, extracted.textless_page_count,
                extracted.character_count, len(chunks),
            )
            if not completed:
                await self._cleanup(fingerprint, lease.owner_id, lease.document_id, lease.lease_token)
                logger.warning("Ingestion lease lost before publication job_id=%s", job_id)
            else:
                logger.info(
                    "Ingestion completed job_id=%s pages=%d chunks=%d",
                    job_id,
                    extracted.page_count,
                    len(chunks),
                )
            return completed
        except PermanentIngestionError as exc:
            code, permanent = exc.code, True
        except LeaseLost:
            code = "WORKER_LEASE_LOST"
        except ObjectStoreUnavailable:
            code = "OBJECT_STORAGE_UNAVAILABLE"
        except EmbeddingProviderError:
            code = "EMBEDDING_PROVIDER_UNAVAILABLE"
        except ChromaUnavailable:
            code = "VECTOR_STORE_UNAVAILABLE"
        except Exception:  # noqa: BLE001 - preserve internal details outside logs/API
            code = "INGESTION_FAILED"

        await self._repository.fail(
            job_id, lease.lease_token, lease.document_id, version_id,
            code, lease.max_attempts, permanent,
        )
        if namespace:
            await self._cleanup(namespace, lease.owner_id, lease.document_id, lease.lease_token)
        logger.warning("Ingestion attempt failed job_id=%s error_code=%s", job_id, code)
        return False

    async def _cleanup(self, namespace: str, owner_id: UUID,
                       document_id: UUID, attempt_id: UUID) -> None:
        try:
            await asyncio.to_thread(
                self._vectors.delete_attempt,
                namespace, str(owner_id), str(document_id), str(attempt_id),
            )
        except ChromaUnavailable:
            logger.warning("Attempt vector cleanup deferred document_id=%s", document_id)


def _vector_records(chunks: list[TextChunk], embeddings: list[list[float]],
                    owner_id: UUID, document_id: UUID, version_id: UUID,
                    attempt_id: UUID, filename: str, fingerprint: str) -> tuple[list[str], list[dict]]:
    identifiers: list[str] = []
    metadata: list[dict] = []
    for chunk in chunks:
        raw = f"{document_id}:{attempt_id}:{chunk.page_number}:{chunk.chunk_index}"
        identifiers.append(hashlib.sha256(raw.encode()).hexdigest())
        metadata.append({
            "owner_id": str(owner_id),
            "document_id": str(document_id),
            "document_version": str(version_id),
            "attempt_id": str(attempt_id),
            "original_filename": filename,
            "page_number": chunk.page_number,
            "chunk_index": chunk.chunk_index,
            "index_fingerprint": fingerprint,
        })
    if len(chunks) != len(embeddings):
        raise EmbeddingProviderError("Embedding count does not match chunks")
    return identifiers, metadata
