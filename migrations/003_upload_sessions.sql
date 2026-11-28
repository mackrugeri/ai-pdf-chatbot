-- Upload staging records remain separate from verified document metadata.
CREATE TABLE upload_sessions (
    id uuid PRIMARY KEY,
    document_id uuid NOT NULL UNIQUE,
    owner_id uuid NOT NULL REFERENCES users(id),
    original_filename varchar(255) NOT NULL,
    expected_size_bytes bigint NOT NULL CHECK (expected_size_bytes BETWEEN 1 AND 20971520),
    staging_key text NOT NULL UNIQUE CHECK (length(staging_key) BETWEEN 1 AND 2048),
    state text NOT NULL CHECK (state IN ('awaiting_upload', 'completing', 'completed', 'duplicate', 'rejected', 'expired')),
    staging_version_id text,
    sha256 char(64) CHECK (sha256 IS NULL OR sha256 ~ '^[0-9a-f]{64}$'),
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_upload_sessions_expiry ON upload_sessions (expires_at, id)
    WHERE state IN ('awaiting_upload', 'completing');
CREATE INDEX ix_upload_sessions_owner ON upload_sessions (owner_id, created_at DESC, id DESC);
