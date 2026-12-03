"""Owner-scoped document discovery in PostgreSQL."""

from __future__ import annotations

import base64
import json
from datetime import datetime
from uuid import UUID

from app.api.errors import APIError
from app.schemas.common import DocumentStatus, Pagination
from app.schemas.documents import DocumentList, DocumentResponse
from app.storage.postgres.connection import DatabasePool


def _encode_cursor(created_at: datetime, document_id: UUID) -> str:
    raw = json.dumps([created_at.isoformat(), str(document_id)], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        timestamp, identifier = json.loads(raw)
        parsed = datetime.fromisoformat(timestamp)
        if parsed.tzinfo is None:
            raise ValueError
        return parsed, UUID(identifier)
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        raise APIError(422, "INVALID_CURSOR", "The pagination cursor is invalid.") from None


class DocumentRepository:
    def __init__(self, pool: DatabasePool) -> None:
        self._pool = pool

    async def list(self, owner_id: UUID, page: Pagination) -> DocumentList:
        cursor_value = _decode_cursor(page.cursor) if page.cursor else None
        async with self._pool.connection() as connection:
            if cursor_value:
                created_at, document_id = cursor_value
                cursor = await connection.execute(
                    """SELECT id, original_filename, state, page_count, textless_page_count,
                              chunk_count,created_at,updated_at
                       FROM documents WHERE owner_id=%s AND deleted_at IS NULL
                         AND (created_at, id) < (%s, %s)
                       ORDER BY created_at DESC, id DESC LIMIT %s""",
                    (owner_id, created_at, document_id, page.limit + 1),
                )
            else:
                cursor = await connection.execute(
                    """SELECT id, original_filename, state, page_count, textless_page_count,
                              chunk_count,created_at,updated_at
                       FROM documents WHERE owner_id=%s AND deleted_at IS NULL
                       ORDER BY created_at DESC, id DESC LIMIT %s""",
                    (owner_id, page.limit + 1),
                )
            rows = await cursor.fetchall()
        has_more = len(rows) > page.limit
        rows = rows[: page.limit]
        items = [
            DocumentResponse(
                id=row[0], original_filename=row[1], status=DocumentStatus(row[2]),
                page_count=row[3], textless_page_count=row[4], chunk_count=row[5],
                created_at=row[6], updated_at=row[7],
            )
            for row in rows
        ]
        next_cursor = _encode_cursor(rows[-1][6], rows[-1][0]) if has_more and rows else None
        return DocumentList(items=items, next_cursor=next_cursor)

    async def get(self, owner_id: UUID, document_id: UUID) -> DocumentResponse:
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """SELECT id, original_filename, state, page_count, textless_page_count,
                          chunk_count,created_at,updated_at
                   FROM documents WHERE id=%s AND owner_id=%s AND deleted_at IS NULL""",
                (document_id, owner_id),
            )
            row = await cursor.fetchone()
        if row is None:
            raise APIError(404, "DOCUMENT_NOT_FOUND", "Document was not found.")
        return DocumentResponse(
            id=row[0], original_filename=row[1], status=DocumentStatus(row[2]),
            page_count=row[3], textless_page_count=row[4], chunk_count=row[5],
            created_at=row[6], updated_at=row[7],
        )

    async def get_object_reference(self, owner_id: UUID, document_id: UUID) -> tuple[str, str]:
        async with self._pool.connection() as connection:
            cursor = await connection.execute(
                """SELECT object_key, object_version_id FROM documents
                   WHERE id=%s AND owner_id=%s AND deleted_at IS NULL
                     AND state NOT IN ('deleting','deleted')""",
                (document_id, owner_id),
            )
            row = await cursor.fetchone()
        if row is None:
            raise APIError(404, "DOCUMENT_NOT_FOUND", "Document was not found.")
        if not row[1]:
            raise APIError(409, "DOCUMENT_NOT_AVAILABLE", "The document file is not available.")
        return row[0], row[1]
