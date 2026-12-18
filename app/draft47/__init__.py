"""Opt-in guarded profile. One verified result per meeting; no external endpoint."""

import hashlib
import json
import os
import secrets
import time
from pathlib import Path

from sqlalchemy import select

from app.ai import ProcessingError, VerifiedActions
from app.db import MeetingAnalysis, MeetingReport, now

from . import outline
from .draft import draft
from .request import request

PROFILE = "minutes-draft-47"
MODEL = json.loads(Path(__file__).with_name("model.json").read_text())
SPOOL = Path("/tmp/draft47-stage")


def scoped():
    return os.getenv("DRAFT47_CLAIM") == "v1" and os.getenv("DRAFT47_FULL") == "1"


def enabled():
    name = os.getenv("MINUTES_DRAFT_PROFILE", "legacy")
    if name == "legacy":
        return False
    if name != PROFILE or not (
        os.getenv("MINUTES_ENV") == "staging"
        or (os.getenv("MINUTES_ENV") == "production" and scoped())
    ):
        raise ProcessingError("invalid_draft_profile")
    return True


def exchange(payload):
    # Private tmpfs inside the worker. Only the trusted stage operator may write receipts.
    SPOOL.mkdir(mode=0o700, exist_ok=True)
    tag = secrets.token_hex(16)
    raw = json.dumps(payload, ensure_ascii=False).encode()
    digest = hashlib.sha256(raw).hexdigest()
    pending, ready, tmp = [
        SPOOL / (tag + suffix) for suffix in (".request", ".reply", ".tmp")
    ]
    try:
        if len(raw) > 2_000_000:
            raise ProcessingError("draft47_input_too_large")
        tmp.write_bytes(raw)
        tmp.replace(pending)
        end = time.monotonic() + 600
        while not ready.exists():
            if time.monotonic() >= end:
                raise ProcessingError("draft47_timeout")
            time.sleep(0.25)
        if ready.stat().st_size > 2_000_000:
            raise ProcessingError("draft47_invalid_receipt")
        item = json.loads(ready.read_bytes())
        if scoped() and item == {
            "status": "deferred",
            "tag": tag,
            "request_sha256": digest,
        }:
            raise ProcessingError("draft47_defer")
        if (
            item["status"] != "verified"
            or item["profile"] != PROFILE
            or item["request_sha256"] != digest
            or item["tag"] != tag
            or item["weights"] != MODEL["sha256"]
            or item["image"] != MODEL["lab_image_id"]
        ):
            raise ProcessingError("draft47_unverified")
        return item["reply"]
    finally:
        for path in (pending, ready, tmp):
            path.unlink(missing_ok=True)


def generate(segments, claim=None):
    if not enabled():
        raise ProcessingError("invalid_draft_profile")
    if os.getenv("DRAFT47_FULL") == "1":
        return complete(segments, claim)
    try:
        payload = request(segments)
        reply = exchange(payload)
        return format_draft(
            segments, draft(segments, parse(reply, payload["messages"][0]["content"]))
        )
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError):
        raise ProcessingError("draft47_invalid_output") from None


def parse(reply, content):
    tokens = reply["usage"]
    if (
        len(reply["choices"]) != 1
        or reply["choices"][0]["finish_reason"] != "stop"
        or not len(content.encode()) // 7
        < tokens["prompt_tokens"]
        <= tokens["total_tokens"]
        < MODEL["context"]
    ):
        raise ProcessingError("draft47_incomplete")
    return json.loads(reply["choices"][0]["message"]["content"])


def complete(segments, claim=None):
    if not enabled():
        raise ProcessingError("invalid_draft_profile")
    try:
        payload = outline.bundle(segments)
        if scoped():
            if not claim:
                raise ProcessingError("draft47_missing_claim")
            payload["claim"] = claim
        replies = exchange(payload)
        text = payload["main"]["messages"][0]["content"]
        raw = parse(replies["main"], text)
        details = parse(
            replies["outline"],
            outline.GUIDE
            + text[len(Path(__file__).with_name("prompt.txt").read_text()) :],
        )
        full, actions, sections = format_draft(segments, draft(segments, raw))
        sections.update(outline.render(segments, details))
        return full, actions, sections
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError):
        raise ProcessingError("draft47_invalid_output") from None


def format_draft(segments, result):
    actions = VerifiedActions()
    topic = (
        " ".join(x["text"] for x in result["summary"])
        or "Недостаточно данных для краткого итога."
    )
    parts = ["Черновик · требуется проверка", topic]
    for row in result["tasks"]:
        if len(row["text"]) > 1500 or len(actions) >= 50:
            raise ProcessingError("draft47_action_limit")
        actions.append(
            {
                "text": row["text"],
                "owner": None,
                "evidence": row["evidence"],
                "source_seconds": int(segments[row["s"] - 1]["start"]),
            }
        )
    actions.unverified_count = sum(r.get("kind") == "tasks" for r in result["review"])

    def section(title, rows):
        warning = " · цитата повторяется, сверьте реплику"
        return title + "\n" + "\n".join(
            f"• {r['text']} [#{r['s']}]" + (warning if r.get("source", {}).get("repeated") else "")
            for r in rows
        )

    for name, title in (
        ("decisions", "Решения для подтверждения"),
        ("tasks", "Поручения для подтверждения"),
        ("notes", "Рекомендации и вопросы"),
    ):
        if result[name]:
            parts.append(section(title, result[name]))
    for kind, title in (
        ("summary", "Проверить вывод"),
        ("decisions", "Сверить статус решения"),
        ("tasks", "Сверить поручение"),
    ):
        rows = [r for r in result["review"] if r["kind"] == kind]
        if rows:
            parts.append(section(title, rows))
    full = "\n\n".join(parts)
    task_text = (
        section("Черновики поручений", result["tasks"])
        if actions
        else "Нет поручений с подтвержденным источником."
    )
    if actions.unverified_count:
        task_text += "\nЕсть спорные пункты. Сверьте полный протокол."
    brief = (
        topic
        + f"\nПоручений для проверки: {len(actions)}. Фрагментов о решениях для сверки: "
        + str(
            len(result["decisions"])
            + sum(x["kind"] == "decisions" for x in result["review"])
        )
    )
    return (
        full,
        actions,
        {
            "tldr": brief,
            "protocol": full,
            "meeting_notes": full,
            "action_items": task_text,
        },
    )


def publish(session, meeting, sections):
    # Worker holds the meeting row until actions and sections are committed together.
    job = session.get(MeetingAnalysis, meeting.id, with_for_update=True)
    existing = {
        r.template_id: r
        for r in session.scalars(
            select(MeetingReport)
            .where(MeetingReport.meeting_id == meeting.id)
            .with_for_update()
        )
    }
    if (job and job.status == "processing") or any(
        key in sections and row.status not in ("queued", "failed")
        for key, row in existing.items()
    ):
        raise ProcessingError("draft47_report_conflict")
    for key, content in sections.items():
        row = existing.get(key)
        if row is None:
            row = MeetingReport(meeting_id=meeting.id, template_id=key)
            session.add(row)
        row.content, row.status, row.error_code, row.updated_at = (
            content,
            "ready",
            None,
            now(),
        )
    if job and not any(r.status == "queued" for r in existing.values()):
        job.status, job.step, job.error_code = "ready", "done", None
        job.completed = job.total = len(sections)
        job.updated_at = now()
