"""Per-worker-process integration lifecycle for durable ingestion tasks."""

from __future__ import annotations

from app.config import Settings
from app.services.answer_jobs import AnswerJobService
from app.services.ingestion import IngestionService
from app.storage.chroma.client import ChromaClient
from app.storage.object_store.client import S3ObjectStore
from app.storage.postgres.connection import DatabasePool


class WorkerRuntime:
    def __init__(self) -> None:
        self.settings = Settings()
        self.pool: DatabasePool | None = None
        self.ingestion: IngestionService | None = None
        self.answering: AnswerJobService | None = None

    async def open(self) -> None:
        if self.settings.database_url is None:
            raise RuntimeError("DATABASE_URL is required for ingestion workers")
        if not self.settings.object_storage_endpoint or not self.settings.object_storage_bucket:
            raise RuntimeError("Object storage is required for ingestion workers")
        if not self.settings.chroma_host:
            raise RuntimeError("CHROMA_HOST is required for ingestion workers")
        pool_settings = self.settings.model_copy(
            update={"db_pool_min_size": 0, "db_pool_max_size": 1}
        )
        self.pool = DatabasePool(pool_settings)
        try:
            await self.pool.open()
            object_store = S3ObjectStore(self.settings)
            vectors = ChromaClient(self.settings)
            self.ingestion = IngestionService(self.settings, self.pool, object_store, vectors)
            self.answering = AnswerJobService(self.settings, self.pool, object_store, vectors)
        except BaseException:
            await self.pool.close()
            self.pool = None
            raise

    async def close(self) -> None:
        if self.pool is not None:
            await self.pool.close()
            self.pool = None

