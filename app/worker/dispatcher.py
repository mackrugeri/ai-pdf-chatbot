"""Poll PostgreSQL's outbox and publish confirmed job-ID-only messages."""

from __future__ import annotations

import asyncio
import logging

from app.config import Settings
from app.storage.postgres.connection import DatabasePool
from app.storage.postgres.jobs import JobRepository
from app.storage.postgres.outbox import OutboxRepository
from app.worker.celery_app import celery_app

logger = logging.getLogger(__name__)
TASK_BY_TYPE = {
    "ingestion": "app.worker.tasks.ingest_document",
    "answer": "app.worker.tasks.answer_question",
}


def _publish(task_name: str, job_id: str, event_id: str, queue: str) -> None:
    celery_app.send_task(
        task_name,
        kwargs={"job_id": job_id},
        task_id=event_id,
        queue=queue,
        retry=False,
    )


async def run_dispatcher() -> None:
    config = Settings()
    if config.database_url is None or config.broker_url is None:
        raise RuntimeError("DATABASE_URL and BROKER_URL are required for outbox dispatch")
    pool = DatabasePool(config)
    await pool.open()
    outbox = OutboxRepository(pool)
    jobs = JobRepository(pool)
    logger.info("Outbox dispatcher started")
    try:
        while True:
            recovered = await jobs.recover_expired_leases()
            if recovered:
                logger.warning("Expired worker leases recovered count=%d", recovered)
            messages = await outbox.claim()
            for message in messages:
                task_name = TASK_BY_TYPE.get(message.job_type)
                if task_name is None:
                    await outbox.schedule_retry(message.event_id, message.lease_token, message.attempts)
                    logger.error("No task route configured job_type=%s", message.job_type)
                    continue
                try:
                    await asyncio.to_thread(
                        _publish,
                        task_name,
                        str(message.job_id),
                        str(message.event_id),
                        config.ingestion_queue if message.job_type == "ingestion" else config.answer_queue,
                    )
                    await outbox.mark_published(message.event_id, message.lease_token)
                except Exception:  # noqa: BLE001 - keep details out of application logs
                    await outbox.schedule_retry(message.event_id, message.lease_token, message.attempts)
                    logger.warning("Outbox publish failed event_id=%s", message.event_id)
            await asyncio.sleep(config.outbox_poll_seconds)
    finally:
        await pool.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(run_dispatcher())


if __name__ == "__main__":
    main()
