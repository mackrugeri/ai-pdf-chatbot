"""Bounded cleanup of encrypted answer results past their retention window."""

from __future__ import annotations

import logging

from app.storage.object_store.client import ObjectStoreUnavailable, S3ObjectStore
from app.storage.postgres.jobs import JobRepository

logger = logging.getLogger(__name__)


class ResultCleanupService:
    def __init__(self, jobs: JobRepository, store: S3ObjectStore, batch_size: int) -> None:
        self._jobs = jobs
        self._store = store
        self._batch_size = batch_size

    async def run_once(self) -> int:
        items = await self._jobs.claim_expired_answer_results(limit=self._batch_size)
        removed = 0
        for item in items:
            try:
                await self._store.delete_version(item.object_key, item.version_id)
                await self._jobs.complete_answer_result_cleanup(item.job_id, item.lease_token)
                removed += 1
            except ObjectStoreUnavailable:
                await self._jobs.release_answer_result_cleanup(item.job_id, item.lease_token)
                logger.warning("Expired answer result cleanup deferred job_id=%s", item.job_id)
        return removed
