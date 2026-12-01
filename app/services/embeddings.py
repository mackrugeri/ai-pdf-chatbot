"""Bounded embedding batches for fake CPU development and Ollama deployments."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re

from app.config.models import ModelSettings

FAKE_EMBEDDING_DIMENSIONS = 384
MAX_EMBEDDING_DIMENSIONS = 8192


class EmbeddingProviderError(RuntimeError):
    """Embedding backend failed or returned an invalid vector batch."""


class EmbeddingProvider:
    def __init__(self, settings: ModelSettings, batch_size: int, *, query: bool = False) -> None:
        self._settings = settings
        self._batch_size = batch_size
        self._model = None
        self._endpoint = settings.ollama_query_embedding_url if query else settings.ollama_ingestion_embedding_url
        if settings.model_backend == "ollama":
            from llama_index.embeddings.ollama import OllamaEmbedding

            self._model = OllamaEmbedding(
                model_name=settings.embedding_model,
                base_url=self._endpoint,
                embed_batch_size=batch_size,
                num_workers=1,
                client_kwargs={"timeout": settings.model_timeout_seconds},
            )

    @property
    def identity(self) -> str:
        return embedding_identity(self._settings)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        vectors: list[list[float]] = []
        for offset in range(0, len(texts), self._batch_size):
            batch = texts[offset : offset + self._batch_size]
            if self._model is None:
                vectors.extend(_fake_embedding(text) for text in batch)
            else:
                try:
                    result = await asyncio.to_thread(
                        self._model.get_text_embedding_batch,
                        batch,
                        show_progress=False,
                    )
                except Exception as exc:
                    raise EmbeddingProviderError("Embedding provider request failed") from exc
                batch_vectors = [list(vector) for vector in result]
                _validate_vectors(batch_vectors, len(batch))
                vectors.extend(batch_vectors)
            if self._model is None:
                _validate_vectors(vectors[-len(batch) :], len(batch))
        return vectors


def embedding_identity(settings: ModelSettings) -> str:
    if settings.model_backend == "fake":
        return f"fake-hash-v1:{FAKE_EMBEDDING_DIMENSIONS}"
    # Endpoint is deployment configuration; moving the same model between CPU/GPU hosts preserves index identity.
    return f"ollama:{settings.embedding_model}"


def index_fingerprint(settings: ModelSettings, identity: str) -> str:
    payload = {
        "embedding": identity,
        "chunk_characters": settings.ingestion_chunk_characters,
        "chunk_overlap": settings.ingestion_chunk_overlap_characters,
        "format": "page-aware-v1",
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _validate_vectors(vectors: list[list[float]], expected: int) -> None:
    if len(vectors) != expected or not vectors:
        raise EmbeddingProviderError("Embedding provider returned an invalid batch")
    dimension = len(vectors[0])
    if not 1 <= dimension <= MAX_EMBEDDING_DIMENSIONS:
        raise EmbeddingProviderError("Embedding vector dimension is unsupported")
    for vector in vectors:
        if len(vector) != dimension or any(not math.isfinite(value) for value in vector):
            raise EmbeddingProviderError("Embedding provider returned inconsistent vectors")


def _fake_embedding(text: str) -> list[float]:
    """Stable feature-hash vectors for local pipeline wiring, never for quality claims."""
    values = [0.0] * FAKE_EMBEDDING_DIMENSIONS
    tokens = re.findall(r"[\w]+", text.casefold())
    for token in tokens:
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        index = int.from_bytes(digest[:4], "big") % FAKE_EMBEDDING_DIMENSIONS
        values[index] += 1.0 if digest[4] & 1 else -1.0
    norm = math.sqrt(sum(value * value for value in values)) or 1.0
    return [value / norm for value in values]
