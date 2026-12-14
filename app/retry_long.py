"""Operator-only recovery of one verified import after a decoder-limit failure."""

import hashlib
import json
import os
import re
import sys
from uuid import UUID

from sqlalchemy import select, text

from app.db import (
    Action,
    Meeting,
    MeetingAnalysis,
    MeetingReport,
    RecordingImport,
    Session,
    now,
)
from app.settings import DATA_DIR


class Refused(Exception):
    pass


def require(condition, code):
    if not condition:
        raise Refused(code)


def verified_transcript(binding, bundle):
    # Trusted local operator input only. Never accept this through HTTP.
    require(bundle["binding"] == binding, "wrong_binding")
    payload = bundle["payload"]
    require(
        hashlib.sha256(payload.encode()).hexdigest() == bundle["sha256"], "bad_transcript_digest"
    )
    rows = json.loads(payload)
    duration = bundle["samples"] / 16000
    require(
        7200 < duration <= 21600 and isinstance(rows, list) and 0 < len(rows) <= 100000,
        "bad_duration_or_count",
    )
    previous = 0
    for row in rows:
        require(
            isinstance(row, dict)
            and set(row) == {"text", "start", "end"}
            and isinstance(row["text"], str)
            and row["text"].strip()
            and "\x00" not in row["text"]
            and type(row["start"]) in (int, float)
            and type(row["end"]) in (int, float)
            and previous <= row["start"] <= row["end"] <= duration,
            "invalid_transcript",
        )
        previous = row["start"]
    return rows


def retry(binding, *, apply=False, bundle=None):
    """Match an independent receipt, never insert a meeting or reset attempt counts."""
    sid = str(UUID(binding["session_id"]))
    mid = str(UUID(binding["meeting_id"]))
    for key in ("recording_sha256", "request_sha256"):
        require(re.fullmatch("[0-9a-f]{64}", binding[key]), "bad_digest")
    transcript = verified_transcript(binding, bundle) if bundle is not None else None
    require(not apply or transcript or os.getenv("MINUTES_LONG_STT") == "1", "long_stt_disabled")
    with Session.begin() as s:
        if not apply:
            s.execute(text("SET TRANSACTION READ ONLY"))
        s.execute(text("SET LOCAL lock_timeout = '2s'"))

        def rows(query):
            return s.scalars(query.with_for_update() if apply else query).all()

        receipts = rows(select(RecordingImport).where(RecordingImport.session_id == sid))
        require(len(receipts) == 1, "missing_receipt")
        receipt = receipts[0]
        require(
            receipt.meeting_id == mid
            and receipt.complete
            and receipt.recording_sha256 == binding["recording_sha256"]
            and receipt.request_sha256 == binding["request_sha256"],
            "receipt_mismatch",
        )
        meetings = rows(select(Meeting).where(Meeting.id == mid))
        require(len(meetings) == 1, "missing_meeting")
        m = meetings[0]
        require(
            m.status == "failed"
            and m.error_code == "recording_exceeds_two_hours"
            and m.attempts == 1
            and m.transcript is None
            and m.minutes is None,
            "meeting_changed",
        )
        require(
            not s.scalar(select(Action.id).where(Action.meeting_id == mid).limit(1)),
            "actions_exist",
        )
        jobs = rows(select(MeetingAnalysis).where(MeetingAnalysis.meeting_id == mid))
        require(len(jobs) == 1, "missing_analysis")
        job = jobs[0]
        require(
            job.status == "failed"
            and job.step == "upstream_failed"
            and job.error_code == "analysis_upstream_failed"
            and job.completed == job.total == 0
            and job.source_hash is None
            and job.facts is None
            and job.chunk_cache == {},
            "analysis_changed",
        )
        reports = rows(select(MeetingReport).where(MeetingReport.meeting_id == mid))
        require(
            reports
            and all(
                r.status == "failed"
                and r.content is None
                and r.error_code == "analysis_upstream_failed"
                for r in reports
            ),
            "reports_changed",
        )
        require(re.fullmatch(r"[a-f0-9-]{36}\.webm", m.recording), "unsupported_file")
        path = DATA_DIR / "recordings" / m.recording
        require(not path.is_symlink() and path.is_file(), "missing_audio")
        with path.open("rb") as stream:
            require(
                hashlib.file_digest(stream, "sha256").hexdigest() == receipt.recording_sha256,
                "audio_changed",
            )
        if bundle is not None:
            require(
                {r.id: r.template_id for r in reports} == bundle["reports"], "report_set_changed"
            )
        if apply:
            if transcript:
                m.transcript = transcript
            m.status, m.error_code = "queued", None
            stamp = now()
            job.status, job.step, job.error_code, job.updated_at = (
                "queued",
                "waiting_transcript",
                None,
                stamp,
            )
            for report in reports:
                report.status, report.error_code, report.updated_at = "queued", None, stamp
        return len(reports)


if __name__ == "__main__":
    try:
        require(sys.argv[1:] in ([], ["--apply"]), "usage")
        apply = sys.argv[1:] == ["--apply"]
        count = retry(json.loads(sys.stdin.buffer.read(2048)), apply=apply)
        print("queued" if apply else "eligible", count)
    except Refused as exc:
        sys.exit(str(exc))
    except Exception:  # noqa: BLE001 - prevent payload and SQL details in operator logs
        sys.exit("unconfirmed_check_state_before_retry")
