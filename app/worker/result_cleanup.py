"""Periodic process for removing expired private answer-result versions."""

from __future__ import annotations

import asyncio
import logging

from app.config import Settings
from app.services.result_cleanup import ResultCleanupService
from app.storage.object_store.client import S3ObjectStore
from app.storage.postgres.connection import DatabasePool
from app.storage.postgres.jobs import JobRepository

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


async def run() -> None:
    settings = Settings()
    if settings.database_url is None:
        raise RuntimeError("DATABASE_URL is required for result cleanup")
    if not settings.object_storage_endpoint or not settings.object_storage_bucket:
        raise RuntimeError("Object storage is required for result cleanup")
    pool_settings = settings.model_copy(
        update={"db_pool_min_size": 0, "db_pool_max_size": 1}
    )
    pool = DatabasePool(pool_settings)
    await pool.open()
    try:
        service = ResultCleanupService(
            JobRepository(pool),
            S3ObjectStore(settings),
            settings.result_cleanup_batch_size,
        )
        while True:
            removed = await service.run_once()
            if removed:
                logger.info("Expired answer results removed count=%d", removed)
            await asyncio.sleep(settings.result_cleanup_interval_seconds)
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(run())
