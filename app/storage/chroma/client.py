"""Explicit Chroma HTTP client lifecycle, configured per worker process."""

from __future__ import annotations

from threading import Lock
from dataclasses import dataclass

from app.config.chroma import ChromaSettings


class ChromaUnavailable(RuntimeError):
    """Chroma cannot safely serve the requested index operation."""


@dataclass(frozen=True)
class VectorMatch:
    chunk_id: str
    text: str
    metadata: dict
    distance: float


class ChromaClient:
    def __init__(self, settings: ChromaSettings) -> None:
        if not settings.chroma_host:
            raise ValueError("CHROMA_HOST is required for ingestion")
        self._settings = settings
        self._instance = None
        self._lock = Lock()

    def _get_client(self):
        if self._instance is not None:
            return self._instance
        import chromadb
        from chromadb.config import Settings as ChromaClientSettings

        headers = None
        settings = self._settings
        if settings.chroma_auth_token:
            headers = {"Authorization": f"Bearer {settings.chroma_auth_token.get_secret_value()}"}
        client_settings = ChromaClientSettings(
            anonymized_telemetry=False,
            chroma_query_request_timeout_seconds=max(1, int(settings.chroma_timeout_seconds)),
            chroma_logservice_request_timeout_seconds=max(1, int(settings.chroma_timeout_seconds)),
        )
        try:
            with self._lock:
                if self._instance is None:
                    self._instance = chromadb.HttpClient(
                        host=settings.chroma_host,
                        port=settings.chroma_port,
                        ssl=settings.chroma_ssl,
                        headers=headers,
                        settings=client_settings,
                        tenant=settings.chroma_tenant,
                        database=settings.chroma_database,
                    )
        except Exception as exc:
            raise ChromaUnavailable("Chroma client could not be initialized") from exc
        return self._instance

    @staticmethod
    def collection_name(fingerprint: str) -> str:
        return f"aipdf_{fingerprint[:40]}"

    def _collection(self, fingerprint: str):
        name = self.collection_name(fingerprint)
        collection = self._get_client().get_or_create_collection(
            name=name,
            metadata={"hnsw:space": "cosine", "embedding_fingerprint": fingerprint},
        )
        if (collection.metadata or {}).get("embedding_fingerprint") != fingerprint:
            raise ChromaUnavailable("Chroma collection embedding identity mismatch")
        return collection

    def upsert_batch(
        self,
        fingerprint: str,
        ids: list[str],
        embeddings: list[list[float]],
        documents: list[str],
        metadatas: list[dict],
    ) -> None:
        try:
            self._collection(fingerprint).upsert(
                ids=ids, embeddings=embeddings, documents=documents, metadatas=metadatas
            )
        except ChromaUnavailable:
            raise
        except Exception as exc:
            raise ChromaUnavailable("Chroma vector upsert failed") from exc

    def delete_attempt(self, fingerprint: str, owner_id: str, document_id: str, attempt_id: str) -> None:
        try:
            collection = self._get_client().get_collection(name=self.collection_name(fingerprint))
            collection.delete(
                where={"$and": [
                    {"owner_id": owner_id},
                    {"document_id": document_id},
                    {"attempt_id": attempt_id},
                ]}
            )
        except Exception as exc:
            try:
                from chromadb.errors import NotFoundError
            except ImportError:
                raise ChromaUnavailable("Chroma attempt cleanup failed") from exc
            if isinstance(exc, NotFoundError):
                return
            raise ChromaUnavailable("Chroma attempt cleanup failed") from exc

    def count_attempt(self, fingerprint: str, owner_id: str,
                      document_id: str, attempt_id: str) -> int:
        try:
            collection = self._collection(fingerprint)
            return collection.count(
                where={"$and": [
                    {"owner_id": owner_id},
                    {"document_id": document_id},
                    {"attempt_id": attempt_id},
                ]}
            )
        except Exception as exc:
            raise ChromaUnavailable("Chroma attempt count verification failed") from exc

    def query_attempt(self, namespace: str, fingerprint: str, query_embedding: list[float],
                      owner_id: str, document_id: str, version_id: str,
                      attempt_id: str, limit: int) -> list[VectorMatch]:
        try:
            if namespace != self.collection_name(fingerprint):
                raise ChromaUnavailable("Vector namespace does not match its fingerprint")
            collection = self._collection(fingerprint)
            result = collection.query(
                query_embeddings=[query_embedding],
                n_results=limit,
                where={"$and": [
                    {"owner_id": owner_id}, {"document_id": document_id},
                    {"document_version": version_id}, {"attempt_id": attempt_id},
                ]},
                include=["documents", "metadatas", "distances"],
            )
            ids = (result.get("ids") or [[]])[0]
            texts = (result.get("documents") or [[]])[0]
            metadata = (result.get("metadatas") or [[]])[0]
            distances = (result.get("distances") or [[]])[0]
            return [
                VectorMatch(identifier, text, meta, float(distance))
                for identifier, text, meta, distance in zip(ids, texts, metadata, distances, strict=True)
                if text is not None and meta is not None
            ]
        except ChromaUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - provider response details stay private
            raise ChromaUnavailable("Chroma query failed") from exc
