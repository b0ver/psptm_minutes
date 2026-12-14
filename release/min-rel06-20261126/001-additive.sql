-- Review and execute only after coordinated quiescence and backup, never create_all.
BEGIN;
CREATE TABLE recording_supervision (
 session_id varchar(36) PRIMARY KEY,
 started_at timestamptz NOT NULL,
 due_at timestamptz NOT NULL,
 observed_at timestamptz NOT NULL,
 observed_status varchar(24) NOT NULL,
 generation integer NOT NULL,
 decision varchar(24) NOT NULL,
 command_id varchar(36) UNIQUE
);
CREATE TABLE recap_imports (
 session_id varchar(36) PRIMARY KEY REFERENCES recording_imports(session_id),
 meeting_id varchar(36) NOT NULL UNIQUE REFERENCES meetings(id),
 owner varchar(24) NOT NULL
);
COMMIT;
-- Rollback application images without dropping these audit/binding tables.
