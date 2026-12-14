import hashlib
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from sqlalchemy import select

from app import reports, worker
from app.db import Meeting, MeetingAnalysis, MeetingReport, RecordingImport, Session
from app.retry_long import Refused, retry
from app.settings import DATA_DIR


@pytest.fixture
def failed(client, monkeypatch):
    monkeypatch.setenv("MINUTES_LONG_STT", "1")
    sid = str(uuid4())
    data = {"title": "fixture", "import_session": sid}
    upload = client.post("/api/meetings", data=data, files={"recording": ("test.webm", b"fixture")})
    assert upload.status_code == 201
    mid = upload.json()["id"]
    with Session.begin() as s:
        m = s.get(Meeting, mid)
        m.status, m.error_code, m.attempts = "failed", "recording_exceeds_two_hours", 1
        assert reports.fail_upstream(s, m)
        receipt = s.get(RecordingImport, sid)
        return {
            "meeting_id": mid,
            "session_id": sid,
            "recording_sha256": hashlib.sha256(b"fixture").hexdigest(),
            "request_sha256": receipt.request_sha256,
        }


def test_dry_run_and_concurrent_retry_once(failed):
    mid = failed["meeting_id"]
    with Session() as s:
        ids = set(s.scalars(select(MeetingReport.id)))
    assert retry(failed) == len(ids) > 0

    def run(_):
        try:
            return retry(failed, apply=True)
        except Refused as exc:
            assert str(exc) == "meeting_changed"
            return 0

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(run, range(2))) == [0, len(ids)]
    with Session() as s:
        m = s.scalars(select(Meeting)).one()
        assert (m.id, m.status, m.attempts) == (mid, "queued", 1)
        assert s.scalars(select(RecordingImport)).one().meeting_id == mid
        job = s.get(MeetingAnalysis, mid)
        assert (job.status, job.step) == ("queued", "waiting_transcript")
        assert (
            set(s.scalars(select(MeetingReport.id).where(MeetingReport.status == "queued"))) == ids
        )

    def recognize(_):
        return [{"start": 0, "end": 1, "text": "fixture"}]

    assert worker.process_one(recognize, lambda t: ("fixture", []))
    assert not worker.process_one(recognize, lambda t: ("fixture", []))
    with Session() as s:
        m = s.get(Meeting, mid)
        assert m.status == "ready" and m.attempts == 2
    with pytest.raises(Refused, match="meeting_changed"):
        retry(failed, apply=True)


@pytest.mark.parametrize(
    "reason",
    [
        "disabled",
        "partial",
        "request_sha256",
        "recording_sha256",
        "other",
        "audio",
        "text",
        "report",
        "analysis",
        "attempts",
    ],
)
def test_safety(failed, reason, monkeypatch):
    mid = failed["meeting_id"]
    with Session.begin() as s:
        m = s.get(Meeting, mid)
        if reason == "disabled":
            monkeypatch.delenv("MINUTES_LONG_STT")
        if reason == "partial":
            s.get(RecordingImport, failed["session_id"]).complete = False
        if reason.endswith("sha256"):
            failed[reason] = "0" * 64
        if reason == "other":
            failed["meeting_id"] = str(uuid4())
        if reason == "audio":
            (DATA_DIR / "recordings" / m.recording).write_bytes(b"changed")
        if reason == "text":
            m.transcript = [{"text": "existing"}]
        if reason == "report":
            s.scalar(select(MeetingReport)).content = "existing"
        if reason == "analysis":
            s.get(MeetingAnalysis, mid).completed = 1
        if reason == "attempts":
            m.attempts = 2
    with pytest.raises(Refused):
        retry(failed, apply=True)
    with Session() as s:
        assert s.get(Meeting, mid).status == "failed"
        assert not s.scalar(select(MeetingReport.id).where(MeetingReport.status == "queued"))


def test_attach_verified_to_existing_meeting(failed, monkeypatch):
    import json

    mid = failed["meeting_id"]
    monkeypatch.delenv("MINUTES_LONG_STT")
    rows = [{"start": 7300.5, "end": 7302, "text": "fixture"}]
    payload = json.dumps(rows)
    with Session() as s:
        reports_now = {r.id: r.template_id for r in s.scalars(select(MeetingReport))}
    bundle = {
        "binding": failed,
        "reports": reports_now,
        "payload": payload,
        "samples": 8340 * 16000,
        "sha256": hashlib.sha256(payload.encode()).hexdigest(),
    }
    for bad in [{"binding": {}}, {"reports": {}}, {"payload": "[]"}, {"samples": 7201 * 16000}]:
        with pytest.raises(Refused):
            retry(failed, apply=True, bundle=bundle | bad)
    assert retry(failed, bundle=bundle) == 5
    with Session() as s:
        assert s.get(Meeting, mid).transcript is None
    assert retry(failed, apply=True, bundle=bundle) == 5
    with pytest.raises(Refused):
        retry(failed, apply=True, bundle=bundle)

    def no_stt(_):
        pytest.fail("duplicate STT")

    assert worker.process_one(no_stt, lambda t: ("fixture", []))
    with Session() as s:
        m = s.scalars(select(Meeting)).one()
        assert m.id == mid and m.transcript == rows and m.status == "ready"
        assert {r.id: r.template_id for r in s.scalars(select(MeetingReport))} == reports_now
