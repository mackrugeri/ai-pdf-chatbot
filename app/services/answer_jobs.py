"""Durable answer worker orchestration over encrypted job payloads."""

from __future__ import annotations

import json
import logging
from uuid import UUID

from app.config import Settings
from app.services.answering import GenerationUnavailable, generate_answer
from app.services.embeddings import (
    EmbeddingProvider,
    EmbeddingProviderError,
    embedding_identity,
    index_fingerprint,
)
from app.services.retrieval import retrieve_evidence
from app.services.secure_payloads import PayloadCipher
from app.storage.chroma.client import ChromaClient, ChromaUnavailable
from app.storage.object_store.client import ObjectStoreUnavailable, S3ObjectStore
from app.storage.postgres.chat import ChatRepository
from app.storage.postgres.connection import DatabasePool
from app.storage.postgres.jobs import JobRepository

logger = logging.getLogger(__name__)
MAX_INPUT_BYTES = 128 * 1024
MAX_RESULT_BYTES = 64 * 1024


class PermanentAnswerError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class AnswerJobService:
    def __init__(self, settings: Settings, pool: DatabasePool,
                 store: S3ObjectStore, vectors: ChromaClient) -> None:
        self._settings = settings
        self._jobs = JobRepository(pool)
        self._chat = ChatRepository(pool)
        self._store = store
        self._vectors = vectors
        self._cipher = (
            PayloadCipher(settings.app_data_encryption_key.get_secret_value())
            if settings.app_data_encryption_key else None
        )
        self._query_embedder = EmbeddingProvider(
            settings, settings.ingestion_embedding_batch_size, query=True
        )

    async def process(self, job_id: UUID) -> bool:
        lease = await self._jobs.claim_answer(job_id, self._settings.job_lease_seconds)
        if lease is None:
            return False
        logger.info("Answer job started job_id=%s attempt=%d", job_id, lease.attempt_count)
        result_key = None
        result_version = None
        try:
            if self._cipher is None:
                raise PermanentAnswerError("PAYLOAD_ENCRYPTION_UNAVAILABLE")
            snapshot = await self._chat.answer_snapshot(job_id, lease.lease_token)
            if snapshot.owner_id != lease.owner_id:
                raise PermanentAnswerError("ANSWER_OWNER_MISMATCH")
            if not await self._chat.snapshots_current(lease.owner_id, list(snapshot.documents)):
                raise PermanentAnswerError("SOURCE_VERSION_CHANGED")
            encrypted = await self._store.read_private(
                snapshot.payload_key, snapshot.payload_version_id, MAX_INPUT_BYTES
            )
            payload = json.loads(self._cipher.decrypt(
                encrypted, context=f"answer-input:{job_id}"
            ))
            question = payload.get("question")
            if not isinstance(question, str) or not question.strip() or len(question) > 2000:
                raise PermanentAnswerError("ANSWER_INPUT_INVALID")
            expected_ids = {str(item.document_id) for item in snapshot.documents}
            actual_ids = {item.get("document_id") for item in payload.get("documents", []) if isinstance(item, dict)}
            if actual_ids != expected_ids:
                raise PermanentAnswerError("ANSWER_INPUT_INVALID")
            expected_fingerprint = index_fingerprint(self._settings, embedding_identity(self._settings))
            if any(item.index_fingerprint != expected_fingerprint for item in snapshot.documents):
                raise PermanentAnswerError("DOCUMENT_INDEX_INCOMPATIBLE")
            if not await self._jobs.set_progress(job_id, lease.lease_token, 1, 4):
                raise PermanentAnswerError("ANSWER_LEASE_LOST")
            query_vectors = await self._query_embedder.embed([question])
            evidence = await retrieve_evidence(
                self._vectors, query_vectors[0], str(lease.owner_id), list(snapshot.documents)
            )
            if not await self._jobs.heartbeat(job_id, lease.lease_token, self._settings.job_lease_seconds):
                raise PermanentAnswerError("ANSWER_LEASE_LOST")
            if not await self._jobs.set_progress(job_id, lease.lease_token, 2, 4):
                raise PermanentAnswerError("ANSWER_LEASE_LOST")
            result = await generate_answer(self._settings, question, evidence)
            if not await self._jobs.heartbeat(job_id, lease.lease_token, self._settings.job_lease_seconds):
                raise PermanentAnswerError("ANSWER_LEASE_LOST")
            if not await self._jobs.set_progress(job_id, lease.lease_token, 3, 4):
                raise PermanentAnswerError("ANSWER_LEASE_LOST")
            result_key = f"private/answer-results/{lease.owner_id}/{job_id}/{lease.lease_token}.enc"
            result_data = self._cipher.encrypt(
                result.model_dump_json().encode(), context=f"answer-result:{job_id}"
            )
            if len(result_data) > MAX_RESULT_BYTES:
                raise PermanentAnswerError("ANSWER_RESULT_TOO_LARGE")
            result_version = await self._store.put_private(result_key, result_data)
            completed = await self._chat.complete_answer(
                job_id, lease.lease_token, result_key, result_version
            )
            if not completed:
                await self._store.delete_version(result_key, result_version)
                return False
            logger.info("Answer job completed job_id=%s sources=%d", job_id, len(result.sources))
            return True
        except PermanentAnswerError as exc:
            code, permanent = exc.code, True
        except EmbeddingProviderError:
            code, permanent = "EMBEDDING_PROVIDER_UNAVAILABLE", False
        except GenerationUnavailable:
            code, permanent = "GENERATION_PROVIDER_UNAVAILABLE", False
        except ChromaUnavailable:
            code, permanent = "VECTOR_STORE_UNAVAILABLE", False
        except ObjectStoreUnavailable:
            code, permanent = "OBJECT_STORAGE_UNAVAILABLE", False
        except (ValueError, TypeError, KeyError, json.JSONDecodeError):
            code, permanent = "ANSWER_INPUT_INVALID", True
        except Exception:  # noqa: BLE001 - never log payload, question, answer, or excerpts
            code, permanent = "ANSWER_JOB_FAILED", False
        finalized = await self._chat.fail_answer(
            job_id, lease.lease_token, code, lease.max_attempts, permanent
        )
        if finalized and result_key and result_version:
            await self._store.delete_version(result_key, result_version)
        logger.warning("Answer job attempt failed job_id=%s error_code=%s", job_id, code)
        return False
