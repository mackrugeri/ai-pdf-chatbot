"""Celery task entry point; job state and retries remain PostgreSQL-owned."""

from __future__ import annotations

import asyncio
import logging
from uuid import UUID

from celery.signals import worker_process_init, worker_process_shutdown

from app.worker.celery_app import celery_app
from app.worker.runtime import WorkerRuntime

logger = logging.getLogger(__name__)
_loop: asyncio.AbstractEventLoop | None = None
_runtime: WorkerRuntime | None = None


@worker_process_init.connect
def initialize_process(**_kwargs) -> None:
    global _loop
    _loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_loop)


@worker_process_shutdown.connect
def shutdown_process(**_kwargs) -> None:
    global _runtime, _loop
    if _runtime is not None and _loop is not None:
        _loop.run_until_complete(_runtime.close())
    _runtime = None
    if _loop is not None:
        _loop.close()
    _loop = None


@celery_app.task(
    name="app.worker.tasks.ingest_document",
    ignore_result=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
    retry_kwargs={"max_retries": None},
)
def ingest_document(job_id: str) -> None:
    global _loop
    if _loop is None:
        _loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_loop)

    async def execute() -> None:
        global _runtime
        if _runtime is None or _runtime.ingestion is None:
            _runtime = WorkerRuntime()
            await _runtime.open()
        assert _runtime.ingestion is not None
        await _runtime.ingestion.process(UUID(job_id))

    try:
        _loop.run_until_complete(execute())
    except Exception:
        # Celery handles infrastructure/process errors; do not log model text or URLs.
        logger.error("Ingestion task infrastructure failed job_id=%s", job_id)
        raise


@celery_app.task(
    name="app.worker.tasks.answer_question",
    ignore_result=True,
    autoretry_for=(Exception,),
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
    retry_kwargs={"max_retries": None},
)
def answer_question(job_id: str) -> None:
    global _loop
    if _loop is None:
        _loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_loop)

    async def execute() -> None:
        global _runtime
        if _runtime is None or _runtime.answering is None:
            _runtime = WorkerRuntime()
            await _runtime.open()
        assert _runtime.answering is not None
        await _runtime.answering.process(UUID(job_id))

    try:
        _loop.run_until_complete(execute())
    except Exception:
        logger.error("Answer task infrastructure failed job_id=%s", job_id)
        raise
