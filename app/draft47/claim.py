"""One read-only admission snapshot for a specific worker attempt."""

import hashlib
import json
from pathlib import Path

from sqlalchemy import text


def digest(segments):
    return hashlib.sha256(
        json.dumps(segments, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def admitted(connection, claim):
    mid, attempt, pid, sha = claim
    if not (type(attempt) is int and attempt > 0 and type(pid) is int and pid > 0):
        return False
    row = connection.execute(
        text("""
        WITH parked AS (
          SELECT id FROM meetings WHERE status='queued'
            AND error_code='draft47_wait:' || CAST(:pid AS text)
            AND json_typeof(transcript)='array' AND transcript::text<>'[]'
        )
        SELECT transcript FROM meetings
        WHERE id=:mid AND attempts=:attempt AND status='processing'
        AND EXISTS (SELECT 1 FROM pg_locks WHERE pid=:pid AND locktype='advisory'
            AND classid=0 AND objid=90601008 AND objsubid=1 AND granted AND mode='ExclusiveLock'
            AND database=(SELECT oid FROM pg_database WHERE datname=current_database()))
        AND NOT EXISTS (SELECT 1 FROM meetings WHERE id<>:mid AND id NOT IN (SELECT id FROM parked)
            AND (status IS NULL OR status NOT IN ('ready','failed')))
        AND NOT EXISTS (SELECT 1 FROM meeting_analysis a LEFT JOIN meetings m ON m.id=a.meeting_id
            WHERE a.status IS NULL OR (a.status NOT IN ('ready','failed') AND NOT
            (a.status='queued' AND (a.meeting_id=:mid OR a.meeting_id IN (SELECT id FROM parked) OR
            (m.status='failed' AND coalesce(json_typeof(m.transcript),'null')='null')))))
        AND NOT EXISTS (SELECT 1 FROM meeting_reports r LEFT JOIN meetings m ON m.id=r.meeting_id
            LEFT JOIN meeting_analysis a ON a.meeting_id=r.meeting_id
            WHERE r.status IS NULL OR (r.status NOT IN ('ready','failed') AND NOT
            (r.status='queued' AND coalesce(a.status,'')='queued' AND
             (r.meeting_id=:mid OR r.meeting_id IN (SELECT id FROM parked) OR (m.status='failed' AND coalesce(json_typeof(m.transcript),'null')='null')))))
        """),
        {"mid": mid, "attempt": attempt, "pid": pid},
    ).one_or_none()
    return row is not None and bool(row[0]) and digest(row[0]) == sha


def probe(tag, expected, claim):
    from app.db import engine

    f = Path("/tmp/draft47-stage") / (tag + ".request")

    def same():
        return hashlib.sha256(f.read_bytes()).hexdigest() == expected

    with engine.connect() as c:
        c.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        c.execute(text("SET LOCAL statement_timeout = '1s'"))
        return same() and admitted(c, claim) and same()
