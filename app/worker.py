import logging
import os
import time

import httpx
from sqlalchemy import select, text, update

from app import ai, reports
from app.db import engine, Session, Meeting, Action
from app.registry import audit
from app.settings import DATA_DIR
from app.stt import create_model, release_model

log = logging.getLogger("minutes.worker")


def transcribe(path):
    from app.media import decode_local
    try:
        audio = decode_local(path)
    except ai.ProcessingError as exc:
        if exc.code != "recording_exceeds_two_hours" or os.getenv("MINUTES_LONG_STT") != "1":
            raise
    else:
        return _transcribe_short(audio)
    # Outside the exception handler so the large decoder traceback can be freed.
    from app.long_audio import transcribe_long
    return transcribe_long(path, create_model, release_model)


def _transcribe_short(audio):
    model = create_model()
    try:
        segments, _ = model.transcribe(audio, language="ru", beam_size=5, vad_filter=True)
        return [{"start": s.start, "end": s.end, "text": s.text.strip()} for s in segments if s.text.strip()]
    finally:
        release_model(model)


def process_one(transcriber=transcribe, extractor=ai.extract, lock_connection=None):
    from app import draft47
    scoped = extractor is ai.extract and draft47.scoped() and os.getenv("MINUTES_DRAFT_PROFILE") == draft47.PROFILE
    with Session.begin() as s:
        stmt = select(Meeting).where(Meeting.status == "queued")
        if scoped:
            # Transcribe new work before resuming this serial worker's saved drafts.
            stmt = stmt.order_by(text("CASE WHEN error_code LIKE 'draft47_wait:%' THEN 1 ELSE 0 END"))
        m = s.scalar(stmt.order_by(Meeting.created_at, Meeting.id).with_for_update(skip_locked=True).limit(1))
        if m is None:
            return False
        m.status, m.error_code = "processing", None
        m.attempts += 1
        meeting_id, filename, transcript = m.id, m.recording, m.transcript
        attempt = m.attempts
    drafting = False
    pid = None
    try:
        if not transcript:
            transcript = transcriber(DATA_DIR / "recordings" / filename)
            if not transcript:
                raise ai.ProcessingError("empty_transcript")
            with Session.begin() as s:
                s.get(Meeting, meeting_id).transcript = transcript
        sections = None
        drafting = extractor is ai.extract and draft47.enabled()
        if drafting:
            claim = None
            if draft47.scoped():
                from app.draft47.claim import digest
                if lock_connection is None:
                    raise ai.ProcessingError("draft47_missing_lock")
                pid = lock_connection.scalar(text("select pg_backend_pid()"))
                claim = [meeting_id, attempt, pid, digest(transcript)]
                with Session.begin() as s:
                    # Only this worker can claim these stored transcripts. Rebind
                    # its deferred rows after a restart under the same advisory lock.
                    from app.draft47.claim import admitted
                    s.execute(update(Meeting).where(Meeting.status == "queued",
                        Meeting.error_code.startswith("draft47_wait:", autoescape=True),
                        Meeting.error_code != f"draft47_wait:{pid}").values(error_code=f"draft47_wait:{pid}"))
                    if not admitted(s,claim):
                        raise ai.ProcessingError("draft47_defer")
            minutes, candidates, sections = draft47.generate(transcript, claim)
        else:
            minutes, candidates = extractor(transcript)
        if lock_connection is not None:
            lock_connection.execute(text("SELECT 1"))
        with Session.begin() as s:
            m = s.get(Meeting, meeting_id, with_for_update=True)
            if sections is not None:
                if m.status != "processing" or m.attempts != attempt or m.transcript != transcript:
                    raise ai.ProcessingError("draft47_source_changed")
                draft47.publish(s, m, sections)
            for candidate in candidates:
                action = Action(meeting_id=meeting_id, **candidate)
                s.add(action)
                s.flush()
                audit(s, action, "extracted", "local_ai")
            m.minutes, m.status = minutes, "ready"
            m.error_code = "unverified_action_candidates" if getattr(candidates, "unverified_count", 0) else None
    except Exception as e:
        # Never serialize exception text: HTTP exceptions may contain URLs/secrets.
        code = e.code if isinstance(e, ai.ProcessingError) else "local_processing_failed"
        retry = isinstance(e, (httpx.TimeoutException, httpx.ConnectError))
        if isinstance(e, httpx.HTTPStatusError):
            retry = e.response.status_code in (429, 502, 503, 504)
            code = "ollama_http_error"
        with Session.begin() as s:
            m = s.get(Meeting, meeting_id, with_for_update=True)
            if m.attempts != attempt or m.status != "processing":
                return True
            if scoped and pid and code in ("draft47_defer","draft47_timeout"):
                # No result was committed. Do not charge an admission refusal as
                # a transcription failure or permit the legacy analyzer to race.
                m.status, m.error_code = "queued", f"draft47_wait:{pid}"
                m.attempts -= 1
                return False
            m.error_code = code
            m.status = "queued" if retry and m.attempts < 3 else "failed"
            reports.fail_upstream(s, m, draft_failed=drafting or code == "invalid_draft_profile")
        log.warning("job=%s code=%s", meeting_id, code)
        if retry:
            time.sleep(10)
    return True


def recover_interrupted(s):
    s.execute(update(Meeting).where(Meeting.status == "processing", Meeting.attempts < 3)
              .values(status="queued", error_code="worker_recovered"))
    interrupted = s.scalars(select(Meeting).where(Meeting.status == "processing").with_for_update())
    for meeting in interrupted:
        meeting.status, meeting.error_code = "failed", "worker_interrupted"
        reports.fail_upstream(s, meeting)


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    # A session-scoped PostgreSQL lock excludes any other project worker.
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        if not conn.scalar(text("SELECT pg_try_advisory_lock(90601008)")):
            log.error("worker_already_active")
            return
        with Session.begin() as s:
            recover_interrupted(s)
        while True:
            conn.execute(text("SELECT 1"))
            if not process_one(lock_connection=conn):
                time.sleep(2)


if __name__ == "__main__":
    main()
