-- Additive. Run once before enabling the dispatcher. Preserve on rollback.
BEGIN;
SET LOCAL lock_timeout = '2s';
CREATE TABLE recorder_routes (
    session_id varchar(36) PRIMARY KEY,
    slot integer NOT NULL,
    active boolean NOT NULL,
    fingerprint varchar(64) NOT NULL,
    room varchar(64) NOT NULL,
    created_at timestamptz NOT NULL,
    finished_at timestamptz,
    CONSTRAINT recorder_slot_range CHECK (slot BETWEEN 1 AND 4)
);
CREATE UNIQUE INDEX one_active_slot ON recorder_routes (slot) WHERE active;
CREATE UNIQUE INDEX one_active_room ON recorder_routes (room) WHERE active;
COMMIT;
