"""Closed staging DB probe. Never emits meeting or model content."""

import hashlib
import importlib.util
import json
import os
import sys
import time

import httpx
from sqlalchemy import func, select

from app import reports
from app.db import Meeting, MeetingReport, Outbox, Session

if sys.flags.optimize:
    raise SystemExit(1)
assert os.environ["MINUTES_ENV"] == "staging" and os.environ["DB_HOST"] == "127.0.0.1"
assert os.environ["TELEGRAM_ENABLED"] == "0"
mode = sys.argv[1]
if mode == "seed":
    t = json.load(sys.stdin)
    assert len(t) > 1 and t[-1]["end"] >= 3600
    with Session.begin() as s:
        assert not s.scalar(select(func.count()).select_from(Meeting))
        m = Meeting(title="Staging", recording="unused", transcript=t)
        s.add(m)
        s.flush()
        reports.enqueue(s, m, reports.DEFAULT_TYPES)
    print("segments", len(t), "seconds", round(t[-1]["end"]))
    sys.exit()
assert mode in ("check", "rollback")
assert (importlib.util.find_spec("app.draft47") is None) == (mode == "rollback")
for _ in range(30):
    with Session() as s:
        m = s.scalars(select(Meeting)).one()
        if m.status in ("ready", "failed"):
            break
    time.sleep(1)
with Session.begin() as s:
    m = s.scalars(select(Meeting).with_for_update()).one()
    print("meeting", m.status, m.attempts, m.error_code)
    assert m.status == "ready" and m.attempts == 1 and m.minutes
    assert reports.state(s, m.id)["status"] == "ready"
    rows = list(s.scalars(select(MeetingReport)))
    contents = {
        r.template_id: r.content
        for r in rows
        if r.status == "ready" and r.content.strip()
    }
    assert len(contents) == len(rows)
    assert len({contents[k] for k in reports.DEFAULT_TYPES}) == 5
    print(
        "reports",
        {k: len(contents[k]) for k in reports.DEFAULT_TYPES},
        "chapters",
        len(contents["chapters"].split("\n\n")) - 1,
        "quotes",
        contents["key_meanings"].count("«"),
    )
    assert "00:00:" in contents["chapters"] and "«" in contents["key_meanings"]
    reports.enqueue(s, m, reports.DEFAULT_TYPES)
    s.flush()
    assert reports.state(s, m.id)["status"] == "ready"
    assert not s.scalar(select(func.count()).select_from(Outbox))
    with httpx.Client(base_url="http://127.0.0.1:8080", trust_env=False) as api:
        result = api.get("/api/meetings/" + m.id).raise_for_status().json()
        assert result["minutes"] == m.minutes
        analysis = (
            api.get("/api/meetings/" + m.id + "/analysis").raise_for_status().json()
        )
        assert (
            analysis["status"] == "ready"
            and {
                r["id"]: r["content"]
                for r in analysis["reports"]
                if r["status"] == "ready"
            }
            == contents
        )
        assert 1 <= len(contents["chapters"].split("\n\n")) - 1 <= 12
        actions = result["actions"]
        assert all(
            a["status"] == "draft" and a["owner"] is None and a["due_on"] is None
            for a in actions
        )
        assert len({a["text"] for a in actions}) == len(actions)
        print("drafts", len(actions), "outbox", 0)
    print(
        "snapshot",
        hashlib.sha256(
            json.dumps(
                [
                    m.id,
                    m.transcript,
                    m.minutes,
                    contents,
                    sorted(actions, key=lambda a: a["id"]),
                ],
                sort_keys=True,
            ).encode()
        ).hexdigest(),
    )
