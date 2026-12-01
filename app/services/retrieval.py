"""Selected-document retrieval with exact owner/version/attempt filters."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from app.storage.chroma.client import ChromaClient
from app.storage.postgres.chat import SelectedDocument

MAX_EVIDENCE_ITEMS = 8
MAX_CONTEXT_CHARACTERS = 16000
TOP_K_PER_DOCUMENT = 4


@dataclass(frozen=True)
class Evidence:
    source_id: str
    chunk_id: str
    document_id: str
    document_version: str
    filename: str
    page_number: int
    excerpt: str
    distance: float


async def retrieve_evidence(vectors: ChromaClient, query_embedding: list[float],
                            owner_id: str, documents: list[SelectedDocument]) -> list[Evidence]:
    matches: list[Evidence] = []
    for document in documents:
        rows = await asyncio.to_thread(
            vectors.query_attempt,
            document.vector_namespace,
            document.index_fingerprint,
            query_embedding,
            owner_id,
            str(document.document_id),
            str(document.version_id),
            str(document.attempt_id),
            TOP_K_PER_DOCUMENT,
        )
        for row in rows:
            meta = row.metadata
            if (meta.get("owner_id") != owner_id
                    or meta.get("document_id") != str(document.document_id)
                    or meta.get("document_version") != str(document.version_id)
                    or meta.get("attempt_id") != str(document.attempt_id)):
                continue
            page = meta.get("page_number")
            if not isinstance(page, int) or page < 1:
                continue
            excerpt = row.text.strip()[:2400]
            if excerpt:
                matches.append(Evidence(
                    source_id=row.chunk_id,
                    chunk_id=row.chunk_id,
                    document_id=str(document.document_id),
                    document_version=str(document.version_id),
                    filename=document.filename,
                    page_number=page,
                    excerpt=excerpt,
                    distance=row.distance,
                ))
    matches.sort(key=lambda item: item.distance)
    selected: list[Evidence] = []
    remaining = MAX_CONTEXT_CHARACTERS
    for item in matches:
        if len(selected) >= MAX_EVIDENCE_ITEMS or remaining <= 0:
            break
        excerpt = item.excerpt[:remaining]
        if not excerpt:
            continue
        selected.append(Evidence(**{**item.__dict__, "excerpt": excerpt}))
        remaining -= len(excerpt)
    return selected
