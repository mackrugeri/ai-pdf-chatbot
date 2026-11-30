"""Deterministic bounded overlapping text chunks with 1-based page metadata."""

from __future__ import annotations

from dataclasses import dataclass

from app.services.extraction import ExtractedPDF


@dataclass(frozen=True)
class TextChunk:
    page_number: int
    chunk_index: int
    text: str


def chunk_document(
    extracted: ExtractedPDF, chunk_characters: int, overlap_characters: int
) -> tuple[TextChunk, ...]:
    if chunk_characters < 1 or not 0 <= overlap_characters < chunk_characters:
        raise ValueError("Chunk size must be positive and overlap smaller than size")
    chunks: list[TextChunk] = []
    for page in extracted.pages:
        text = page.text.strip()
        start = 0
        page_chunk = 0
        while start < len(text):
            end = min(len(text), start + chunk_characters)
            if end < len(text):
                boundary = text.rfind(" ", start + chunk_characters // 2, end)
                if boundary > start:
                    end = boundary
            value = text[start:end].strip()
            if value:
                chunks.append(TextChunk(page.page_number, page_chunk, value))
                page_chunk += 1
            if end >= len(text):
                break
            next_start = max(start + 1, end - overlap_characters)
            while next_start < end and text[next_start].isspace():
                next_start += 1
            start = next_start
    if not chunks:
        raise ValueError("Chunker received no extractable text")
    return tuple(chunks)
