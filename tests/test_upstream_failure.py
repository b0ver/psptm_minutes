import pytest
from sqlalchemy import select
from app import reports, worker
from app.db import Session, Meeting, MeetingReport, MeetingAnalysis


def seed(status='queued', transcript=None):
    with Session.begin() as s:
        m = Meeting(title='Synthetic upstream', recording='synthetic.wav', status=status, transcript=transcript)
        s.add(m); s.flush()
        reports.enqueue(s, m, ['tldr'])
        return m.id


def check(mid, status):
    with Session() as s:
        assert s.get(MeetingAnalysis, mid).status == status
        report = s.scalar(select(MeetingReport).where(MeetingReport.meeting_id == mid))
        assert report.status == status
        if status == 'failed':
            assert report.error_code == 'analysis_upstream_failed'
            assert s.get(MeetingAnalysis, mid).step == 'upstream_failed'


def test_empty_transcript_failure_terminalizes_new_jobs_only():
    historical = seed()
    with Session.begin() as s:
        s.get(Meeting, historical).status = 'failed'
    mid = seed()
    assert worker.process_one(transcriber=lambda _: [])
    check(mid, 'failed')
    check(historical, 'queued')  # No repair/sweep of historical records.
    assert not reports.process_analysis_one(lambda: pytest.fail('must not invoke LLM'))


def test_explicit_enqueue_on_failed_input_is_terminal_and_idempotent():
    mid = seed('failed')
    check(mid, 'failed')
    with Session.begin() as s:
        reports.enqueue(s, s.get(Meeting, mid), ['tldr'])
    check(mid, 'failed')


def test_existing_transcript_and_completed_report_are_preserved():
    mid = seed('failed', [{'start': 0, 'end': 1, 'text': 'Synthetic'}])
    check(mid, 'queued')
    with Session.begin() as s:
        m = s.get(Meeting, mid)
        assert not reports.fail_upstream(s, m)
        r = s.scalar(select(MeetingReport).where(MeetingReport.meeting_id == mid))
        r.status, r.content = 'ready', 'Keep this result'
        m.transcript = None
        assert reports.fail_upstream(s, m)
    with Session() as s:
        r = s.scalar(select(MeetingReport).where(MeetingReport.meeting_id == mid))
        assert (r.status, r.content) == ('ready', 'Keep this result')


def test_explicit_retry_after_transcript_restored_requeues():
    mid = seed('failed')
    with Session.begin() as s:
        m = s.get(Meeting, mid)
        m.status = 'ready'
        m.transcript = [{'start': 0, 'end': 1, 'text': 'Synthetic'}]
        reports.enqueue(s, m, ['tldr'])
    check(mid, 'queued')


def test_retryable_transcription_error_keeps_waiting(monkeypatch):
    import httpx
    monkeypatch.setattr(worker.time, 'sleep', lambda _: None)
    mid = seed()
    def transient(_):
        raise httpx.ConnectError('synthetic')
    assert worker.process_one(transcriber=transient)
    check(mid, 'queued')
    with Session() as s:
        assert s.get(Meeting, mid).status == 'queued'


@pytest.mark.parametrize('bad_transcript', [[], None, 'invalid', {}])
def test_bad_historical_transcript_cannot_starve_next_valid_transcript(bad_transcript):
    stale = seed(transcript=bad_transcript)
    with Session.begin() as s:
        s.get(Meeting, stale).status = 'failed'
    good = seed('ready', [{'start': 0, 'end': 1, 'text': 'Synthetic'}])
    calls = []

    def unavailable():
        calls.append(True)
        raise worker.ai.ProcessingError('synthetic_failure')

    assert reports.process_analysis_one(unavailable)
    assert calls == [True]
    with Session() as s:
        assert s.get(MeetingAnalysis, good).error_code == 'synthetic_failure'
    check(stale, 'queued')
    assert not reports.process_analysis_one(lambda: pytest.fail('must not invoke LLM'))


def test_last_retry_fails_all_requested_sections_without_touching_other_meetings(monkeypatch):
    import httpx
    monkeypatch.setattr(worker.time, 'sleep', lambda _: None)
    mid = seed()
    with Session.begin() as s:
        meeting = s.get(Meeting, mid)
        meeting.attempts = 2
        reports.enqueue(s, meeting, reports.DEFAULT_TYPES)
    other = seed()

    def transient(_):
        raise httpx.ConnectError('synthetic')

    assert worker.process_one(transcriber=transient)
    check(mid, 'failed')
    check(other, 'queued')
    with Session() as s:
        state = reports.state(s, mid)
        assert s.get(Meeting, mid).attempts == 3
        assert {r['id'] for r in state['reports']} == set(reports.DEFAULT_TYPES)
        assert all(r['status'] == 'failed' and not r['content'] for r in state['reports'])


def test_main_extraction_failure_does_not_cancel_analysis_of_saved_transcript():
    mid = seed()

    def fail(_):
        raise worker.ai.ProcessingError('synthetic_failure')

    assert worker.process_one(
        transcriber=lambda _: [{'start': 0, 'end': 1, 'text': 'Synthetic'}],
        extractor=fail,
    )
    with Session() as s:
        assert s.get(Meeting, mid).status == 'failed'
        assert s.get(Meeting, mid).transcript
    check(mid, 'queued')


def test_interrupted_worker_only_fails_exhausted_jobs_without_transcripts():
    retry = seed('processing')
    exhausted = seed('processing')
    saved = seed('processing', [{'start': 0, 'end': 1, 'text': 'Synthetic'}])
    with Session.begin() as s:
        for mid, attempts in [(retry, 2), (exhausted, 3), (saved, 3)]:
            s.get(Meeting, mid).attempts = attempts
    with Session.begin() as s:
        worker.recover_interrupted(s)
    with Session() as s:
        assert s.get(Meeting, retry).status == 'queued'
        assert s.get(Meeting, exhausted).status == 'failed'
        assert s.get(Meeting, saved).status == 'failed'
    check(retry, 'queued')
    check(exhausted, 'failed')
    check(saved, 'queued')
