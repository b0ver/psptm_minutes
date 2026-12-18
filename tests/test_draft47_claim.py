import pytest
from sqlalchemy import text

from app import draft47, reports
from app.db import Meeting, MeetingAnalysis, MeetingReport, Session, engine
from app.draft47.claim import admitted, digest

DATA = [{"start": 0, "end": 3, "text": "Test only"}]


def test_worker_lease(client):
    with engine.connect() as c:
        pid = c.scalar(text("select pg_backend_pid()"))
        assert c.scalar(text("select pg_try_advisory_lock(90601008)"))
        try:
            with Session.begin() as s:
                m = Meeting(
                    title="Test",
                    recording="test",
                    status="processing",
                    attempts=1,
                    transcript=DATA,
                )
                s.add(m)
                s.flush()
                claim = [m.id, 1, pid, digest(DATA)]
                assert admitted(s, claim)
                reports.enqueue(s, m, reports.DEFAULT_TYPES)
                s.flush()
                assert admitted(s, claim)
                for i, v in enumerate(["unknown", 2, pid + 1, "bad"]):
                    bad = claim.copy()
                    bad[i] = v
                    assert not admitted(s, bad)
                for cls in [MeetingAnalysis, MeetingReport]:
                    row = s.query(cls).first()
                    row.status = "processing"
                    s.flush()
                    assert not admitted(s, claim)
                    row.status = "queued"
                    s.flush()
                    assert admitted(s, claim)
                other = Meeting(
                    title="Other", recording="test", status="queued", transcript=DATA
                )
                s.add(other)
                s.flush()
                assert not admitted(s, claim)
                other.status = "ready"
                s.flush()
                assert admitted(s, claim)
                reports.enqueue(s, other, reports.DEFAULT_TYPES)
                s.flush()
                assert not admitted(s, claim)
                s.get(MeetingAnalysis, other.id).status = "ready"
                s.flush()
                assert not admitted(s, claim)
                c.execute(text("select pg_advisory_unlock(90601008)"))
                s.query(MeetingReport).filter_by(meeting_id=other.id).update(
                    {"status": "ready"}
                )
                assert not admitted(s, claim)
        finally:
            c.execute(text("select pg_advisory_unlock_all()"))


def test_prod_requires_claim(monkeypatch):
    monkeypatch.setenv("MINUTES_ENV", "production")
    monkeypatch.setenv("MINUTES_DRAFT_PROFILE", draft47.PROFILE)
    monkeypatch.setenv("DRAFT47_FULL", "1")
    monkeypatch.setenv("DRAFT47_CLAIM", "v1")
    with pytest.raises(draft47.ProcessingError, match="missing_claim"):
        draft47.generate(DATA)


def test_scoped_guard_keeps_other_services():
    from scripts.ops.draft47_service import scoped_guard

    stub = """ +(select count(*) from meetings where ...)
 +(select count(*) from meeting_reports r ...)
 +(select count(*) from meeting_analysis a ...)
 +(select count(*) from recorder_routes where active)
  jobs.append(pool.submit(ollama))
"""
    args = [stub, "f" * 64, "a" * 32, "b" * 64, ["1" * 36, 1, 42, "c" * 64]]
    for production in (False, True):
        result = scoped_guard(*args, production)
        assert "recorder_routes" in result and "pool.submit(ollama)" in result
        assert ("from meetings where" in result) == (not production)
        assert "from app.draft47.claim import probe" in result
        assert "pool.submit(scope_check)" in result
        assert "pool.submit(probe," not in result
    args[-1][0] = "not-a-valid-id"
    with pytest.raises(ValueError):
        scoped_guard(*args, True)


def test_four_saved_transcripts_one_at_a_time(client, monkeypatch):
    from app import worker
    from app.ai import ProcessingError, VerifiedActions

    monkeypatch.setenv("MINUTES_ENV", "production")
    monkeypatch.setenv("MINUTES_DRAFT_PROFILE", draft47.PROFILE)
    monkeypatch.setenv("DRAFT47_FULL", "1")
    monkeypatch.setenv("DRAFT47_CLAIM", "v1")
    calls = []

    def generate(segments, claim):
        with Session() as s:
            assert admitted(s, claim)
        calls.append(claim[0])
        if len(calls) == 1:
            raise ProcessingError("draft47_timeout")
        return "test", VerifiedActions(), {t: t for t in reports.DEFAULT_TYPES}

    monkeypatch.setattr(draft47, "generate", generate)
    with Session.begin() as s:
        for _ in range(4):
            m = Meeting(title="test", recording="synthetic", transcript=DATA)
            s.add(m)
            s.flush()
            reports.enqueue(s, m, reports.DEFAULT_TYPES)
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as c:
        assert c.scalar(text("select pg_try_advisory_lock(90601008)"))
        try:
            for _ in range(8):
                worker.process_one(lock_connection=c)
        finally:
            c.execute(text("select pg_advisory_unlock_all()"))
    assert len(calls) == 5 and len(set(calls[1:])) == 4
    with Session() as s:
        assert s.query(MeetingReport).filter_by(status="ready").count() == 20
        assert all(m.status == "ready" and m.attempts == 1 for m in s.query(Meeting))
