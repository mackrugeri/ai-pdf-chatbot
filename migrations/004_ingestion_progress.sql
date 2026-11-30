ALTER TABLE documents
    ADD COLUMN textless_page_count integer NOT NULL DEFAULT 0 CHECK (textless_page_count >= 0),
    ADD COLUMN chunk_count integer NOT NULL DEFAULT 0 CHECK (chunk_count >= 0);

CREATE INDEX ix_document_versions_attempt_state
    ON document_versions (attempt_id, state);
