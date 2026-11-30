"""Leased transactional outbox records for at-least-once broker delivery."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from app.storage.postgres.connection import DatabasePool


@dataclass(frozen=True)
class OutboxMessage:
    event_id: UUID
    job_id: UUID
    job_type: str
    lease_token: UUID
    payload: dict
    attempts: int


class OutboxRepository:
    def __init__(self, pool: DatabasePool) -> None:
        self._pool = pool

    async def claim(self, limit: int = 20, lease_seconds: int = 60) -> list[OutboxMessage]:
        token_by_id: dict[UUID, UUID] = {}
        async with self._pool.connection() as connection, connection.transaction():
            cursor = await connection.execute(
                """SELECT e.id,e.job_id,j.job_type,e.payload,e.attempts
                   FROM outbox_events e JOIN jobs j ON j.id=e.job_id
                   WHERE e.published_at IS NULL AND e.available_at<=now()
                     AND (e.lease_expires_at IS NULL OR e.lease_expires_at<=now())
                   ORDER BY e.available_at,e.created_at,e.id LIMIT %s
                   FOR UPDATE OF e SKIP LOCKED""",
                (limit,),
            )
            rows = await cursor.fetchall()
            now_cursor = await connection.execute("SELECT now()")
            now: datetime = (await now_cursor.fetchone())[0]
            messages = []
            for event_id, job_id, job_type, payload, attempts in rows:
                token = uuid4()
                await connection.execute(
                    """UPDATE outbox_events SET lease_token=%s,
                       lease_expires_at=%s+(%s * interval '1 second'),attempts=attempts+1
                       WHERE id=%s""",
                    (token, now, lease_seconds, event_id),
                )
                messages.append(OutboxMessage(event_id, job_id, job_type, token, payload, attempts + 1))
        return messages

    async def mark_published(self, event_id: UUID, token: UUID) -> bool:
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """UPDATE outbox_events SET published_at=now(),lease_token=NULL,
                   lease_expires_at=NULL,last_error_code=NULL
                   WHERE id=%s AND lease_token=%s AND published_at IS NULL""",
                (event_id, token),
            )
            return cursor.rowcount == 1

    async def schedule_retry(self, event_id: UUID, token: UUID, attempts: int) -> None:
        delay = min(60, 2 ** min(attempts, 6))
        async with self._pool.connection() as connection:
            await connection.execute(
                """UPDATE outbox_events SET lease_token=NULL,lease_expires_at=NULL,
                   available_at=now()+(%s * interval '1 second'),
                   last_error_code='BROKER_PUBLISH_FAILED'
                   WHERE id=%s AND lease_token=%s AND published_at IS NULL""",
                (delay, event_id, token),
            )
