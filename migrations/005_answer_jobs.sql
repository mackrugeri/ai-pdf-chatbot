ALTER TABLE jobs
    ADD COLUMN payload_version_id text,
    ADD COLUMN result_version_id text,
    ADD COLUMN result_expires_at timestamptz;

CREATE TABLE job_documents (
    job_id uuid NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    owner_id uuid NOT NULL,
    document_id uuid NOT NULL,
    document_version_id uuid NOT NULL,
    attempt_id uuid NOT NULL,
    index_fingerprint char(64) NOT NULL CHECK (index_fingerprint ~ '^[0-9a-f]{64}$'),
    vector_namespace text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (job_id, document_id),
    CONSTRAINT fk_job_documents_owner_doc FOREIGN KEY (owner_id, document_id)
        REFERENCES documents(owner_id, id),
    CONSTRAINT fk_job_documents_version FOREIGN KEY (document_id, document_version_id)
        REFERENCES document_versions(document_id, id)
);
CREATE INDEX ix_job_documents_document ON job_documents(owner_id, document_id, job_id);
