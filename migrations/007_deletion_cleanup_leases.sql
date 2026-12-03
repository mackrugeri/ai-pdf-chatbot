ALTER TABLE deletion_tombstones
    ADD COLUMN lease_token uuid,
    ADD COLUMN lease_expires_at timestamptz;

ALTER TABLE deletion_tombstones
    ADD CONSTRAINT ck_deletion_tombstone_lease_pair
    CHECK ((lease_token IS NULL) = (lease_expires_at IS NULL));

CREATE INDEX ix_deletion_tombstones_available
    ON deletion_tombstones (requested_at, id)
    WHERE state IN ('accepted','cleaning');
