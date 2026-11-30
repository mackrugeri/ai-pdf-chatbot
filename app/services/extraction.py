"""Page-preserving, bounded text extraction for accepted PDF bytes."""

from __future__ import annotations

from dataclasses import dataclass

import fitz


class PermanentIngestionError(Exception):
    """Input cannot succeed through a retry without user intervention."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ExtractedPage:
    page_number: int
    text: str


@dataclass(frozen=True)
class ExtractedPDF:
    page_count: int
    pages: tuple[ExtractedPage, ...]
    textless_page_count: int
    character_count: int


def extract_pdf(pdf_bytes: bytes, max_pages: int) -> ExtractedPDF:
    if not pdf_bytes.startswith(b"%PDF-"):
        raise PermanentIngestionError("INVALID_PDF")
    try:
        document = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:  # noqa: BLE001 - provider parser errors are sanitized
        raise PermanentIngestionError("PDF_PARSE_FAILED") from exc
    try:
        if document.needs_pass:
            raise PermanentIngestionError("PDF_ENCRYPTED")
        page_count = document.page_count
        if page_count == 0:
            raise PermanentIngestionError("PDF_EMPTY")
        if page_count > max_pages:
            raise PermanentIngestionError("PDF_PAGE_LIMIT_EXCEEDED")
        pages: list[ExtractedPage] = []
        textless = 0
        characters = 0
        for index in range(page_count):
            try:
                text = document.load_page(index).get_text("text", sort=True)
            except Exception as exc:  # noqa: BLE001 - fail the document, not the worker
                raise PermanentIngestionError("PDF_PAGE_PARSE_FAILED") from exc
            text = text.replace("\x00", "").strip()
            if text:
                pages.append(ExtractedPage(index + 1, text))
                characters += len(text)
            else:
                textless += 1
        if not pages:
            raise PermanentIngestionError("NO_EXTRACTABLE_TEXT")
        return ExtractedPDF(page_count, tuple(pages), textless, characters)
    finally:
        document.close()
