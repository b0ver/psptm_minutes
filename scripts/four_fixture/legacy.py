"""Old API readback of synthetic results from the candidate's disposable database."""

import hashlib
import os
import sys
from pathlib import Path

from sqlalchemy import select, text

from app import api, db
from app.settings import DATA_DIR

if (
    sys.flags.optimize
    or DATA_DIR != Path("/tmp/fixture")
    or os.environ["DB_HOST"] != "127.0.0.1"
    or os.environ["TELEGRAM_ENABLED"] != "0"
    or set(os.listdir("/sys/class/net")) != {"lo"}
    or Path(os.environ["DB_PASSWORD_FILE"]).read_text().strip() != "test-only"
):
    raise SystemExit("not_isolated")
assert Path(api.__file__) == Path("/app/app/api.py") and not hasattr(db, "RecorderRoute")
with db.Session() as s:
    assert s.scalar(text("SHOW transaction_read_only")) == "on"
    assert (
        s.scalar(
            text(
                "select count(*) from pg_tables where schemaname='public' and tablename like '%recorder%route%'"
            )
        )
        >= 1
    )
    meetings = api.meetings()
    assert len(meetings) == 4
    for row in meetings:
        detail = api.meeting(row["id"])
        assert (
            detail["status"] == "ready"
            and detail["recording_complete"]
            and detail["minutes"] == "fixture"
        )
        m = s.get(db.Meeting, row["id"])
        receipt = s.scalars(
            select(db.RecordingImport).where(db.RecordingImport.meeting_id == m.id)
        ).one()
        assert (
            hashlib.sha256((DATA_DIR / "recordings" / m.recording).read_bytes()).hexdigest()
            == receipt.recording_sha256
        )
print("legacy_readback_ok", len(meetings))
