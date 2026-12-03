ALTER TABLE jobs
    ADD COLUMN result_cleanup_lease_token uuid,
    ADD COLUMN result_cleanup_lease_expires_at timestamptz;

ALTER TABLE jobs
    ADD CONSTRAINT ck_jobs_result_cleanup_lease_pair
    CHECK ((result_cleanup_lease_token IS NULL) = (result_cleanup_lease_expires_at IS NULL));

ALTER TABLE jobs
    ADD CONSTRAINT ck_jobs_result_reference_pair
    CHECK ((result_key IS NULL) = (result_version_id IS NULL));

CREATE INDEX ix_jobs_expired_answer_results
    ON jobs (result_expires_at, id)
    WHERE job_type='answer' AND result_key IS NOT NULL;
