"""Periodic, journal-verified cleanup for accepted document deletions."""

from __future__ import annotations

import asyncio
import logging

from app.config import Settings
from app.services.deletion import DocumentDeletionService
from app.storage.chroma.client import ChromaClient
from app.storage.object_store.client import S3ObjectStore
from app.storage.object_store.journal import S3DeletionJournal
from app.storage.postgres.connection import DatabasePool

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


async def run() -> None:
    settings = Settings()
    if settings.database_url is None:
        raise RuntimeError("DATABASE_URL is required for document cleanup")
    if not settings.object_storage_endpoint or not settings.object_storage_bucket:
        raise RuntimeError("Object storage is required for document cleanup")
    if not settings.deletion_journal_endpoint or not settings.deletion_journal_bucket:
        raise RuntimeError("Deletion journal is required for document cleanup")
    if not settings.chroma_host:
        raise RuntimeError("CHROMA_HOST is required for document cleanup")
    pool_settings = settings.model_copy(
        update={"db_pool_min_size": 0, "db_pool_max_size": 1}
    )
    pool = DatabasePool(pool_settings)
    await pool.open()
    try:
        service = DocumentDeletionService(
            pool,
            S3ObjectStore(settings),
            ChromaClient(settings),
            S3DeletionJournal(settings),
        )
        while True:
            try:
                processed = await service.run_once()
            except Exception as exc:  # noqa: BLE001 - never log credentials or object details
                logger.warning("Document cleanup poll failed error_type=%s", type(exc).__name__)
                processed = False
            if not processed:
                await asyncio.sleep(settings.deletion_cleanup_interval_seconds)
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(run())
