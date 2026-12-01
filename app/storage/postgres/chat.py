"""Owner-authorized snapshots of ready document versions for answer jobs."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from app.storage.postgres.connection import DatabasePool


@dataclass(frozen=True)
class SelectedDocument:
    document_id: UUID
    version_id: UUID
    attempt_id: UUID
    index_fingerprint: str
    vector_namespace: str
    filename: str


class ChatRepository:
    def __init__(self, pool: DatabasePool) -> None:
        self._pool = pool

    async def ready_documents(self, owner_id: UUID, document_ids: list[UUID]) -> list[SelectedDocument]:
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """SELECT d.id,d.active_version_id,v.attempt_id,v.index_fingerprint,
                          v.vector_namespace,d.original_filename
                   FROM documents d JOIN document_versions v
                     ON v.document_id=d.id AND v.id=d.active_version_id
                   WHERE d.owner_id=%s AND d.id=ANY(%s) AND d.state='ready'
                     AND d.deleted_at IS NULL AND v.state='ready'
                   ORDER BY d.id""",
                (owner_id, document_ids),
            )
            rows = await cursor.fetchall()
        return [SelectedDocument(*row[:3], row[3].strip(), *row[4:]) for row in rows]

    async def snapshot_is_current(self, connection, owner_id: UUID,
                                  selected: list[SelectedDocument]) -> bool:
        for item in selected:
            cursor = await connection.execute(
                """SELECT 1 FROM documents d JOIN document_versions v
                     ON v.document_id=d.id AND v.id=d.active_version_id
                   WHERE d.owner_id=%s AND d.id=%s AND d.state='ready'
                     AND d.deleted_at IS NULL AND v.state='ready' AND v.id=%s
                     AND v.attempt_id=%s AND v.index_fingerprint=%s""",
                (owner_id, item.document_id, item.version_id, item.attempt_id, item.index_fingerprint),
            )
            if await cursor.fetchone() is None:
                return False
        return True
