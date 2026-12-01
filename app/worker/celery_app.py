"""Celery transport configuration; importing this module performs no I/O."""

from celery import Celery

from app.config import Settings

settings = Settings()
if settings.broker_url is None:
    raise RuntimeError("BROKER_URL is required to configure the worker")

celery_app = Celery(
    "ai_pdf_chatbot",
    broker=settings.broker_url.get_secret_value(),
    include=["app.worker.tasks"],
)
celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_default_delivery_mode="persistent",
    task_default_queue=settings.ingestion_queue,
    task_routes={
        "app.worker.tasks.ingest_document": {"queue": settings.ingestion_queue},
        "app.worker.tasks.answer_question": {"queue": settings.answer_queue},
    },
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=settings.worker_prefetch_count,
    broker_heartbeat=settings.broker_heartbeat_seconds,
    broker_connection_timeout=settings.broker_connect_timeout_seconds,
    broker_connection_retry_on_startup=True,
    broker_transport_options={"confirm_publish": True},
    task_ignore_result=True,
    worker_send_task_events=True,
    task_send_sent_event=True,
)
