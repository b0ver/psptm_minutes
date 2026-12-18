import hashlib
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select

from app import ai, draft47, reports, worker
from app.db import Meeting, MeetingReport, Outbox, Session

TEXT = "Нина, передай образец завтра."
SEGMENTS = [{"start": 12, "end": 15, "text": TEXT}]
TASK = {
    "text": "Передать образец",
    "s": 1,
    "owner": "Нина",
    "due": "завтра",
    "quote": TEXT,
    "basis": "request",
}
RESULT = {
    "insufficient": False,
    "tasks": [TASK],
    "decisions": [],
    "notes": [],
    "summary": [
        {"s": 1, "text": "Проверка образцов."},
        {"s": 1, "text": "Непроверенный вывод."},
    ],
}


def reply(d=RESULT):
    return {
        "choices": [{"finish_reason": "stop", "message": {"content": json.dumps(d)}}],
        "usage": {"prompt_tokens": 2200, "total_tokens": 2400},
    }


@pytest.fixture
def profile(monkeypatch, tmp_path):
    monkeypatch.setenv("MINUTES_ENV", "staging")
    monkeypatch.setenv("MINUTES_DRAFT_PROFILE", draft47.PROFILE)
    monkeypatch.setattr(draft47, "SPOOL", tmp_path)
    return tmp_path


def test_disabled_and_fail_closed(monkeypatch):
    monkeypatch.delenv("MINUTES_DRAFT_PROFILE", raising=False)
    assert not draft47.enabled()
    monkeypatch.setenv("MINUTES_DRAFT_PROFILE", draft47.PROFILE)
    monkeypatch.setenv("MINUTES_ENV", "production")
    with pytest.raises(ai.ProcessingError, match="invalid_draft_profile"):
        draft47.enabled()


@pytest.mark.parametrize(
    "bad", [None, "profile", "image", "weights", "request_sha256", "status", "tag"]
)
def test_receipt_binding(profile, bad):
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(draft47.generate, SEGMENTS)
        for _ in range(100):
            paths = list(profile.glob("*.request"))
            if paths:
                break
            time.sleep(0.02)
        (f,) = paths
        item = {
            "tag": f.stem,
            "request_sha256": hashlib.sha256(f.read_bytes()).hexdigest(),
            "status": "verified",
            "profile": draft47.PROFILE,
            "weights": draft47.MODEL["sha256"],
            "image": draft47.MODEL["lab_image_id"],
            "reply": reply(),
        }
        if bad:
            item[bad] = "wrong"
        tmp = profile / "receipt"
        tmp.write_text(json.dumps(item))
        tmp.replace(f.with_suffix(".reply"))
        if bad:
            with pytest.raises(ai.ProcessingError, match="draft47_unverified"):
                future.result()
        else:
            assert len(future.result()[1]) == 1
        assert not list(profile.iterdir())


def test_worker_ui(profile, monkeypatch, client):
    monkeypatch.setattr(
        draft47, "exchange", lambda _: reply(dict(RESULT, tasks=[TASK, TASK]))
    )
    with Session.begin() as s:
        m = Meeting(title="Synthetic", recording="test", transcript=SEGMENTS)
        s.add(m)
        s.flush()
        mid = m.id
        reports.enqueue(s, m, ["tldr"])
    assert worker.process_one()
    assert not worker.process_one()
    result = client.get("/api/meetings/" + mid).json()
    assert result["status"] == result["analysis"]["status"] == "ready"
    (a,) = result["actions"]
    assert a["status"] == "draft" and a["owner"] is a["due_on"] is None
    assert a["source_seconds"] == 12 and a["evidence"] == TEXT
    with Session() as s:
        assert not s.scalar(select(Outbox))
        brief = s.scalar(
            select(MeetingReport).where(MeetingReport.template_id == "tldr")
        )
        assert "Непроверенный" not in brief.content
        assert "Проверка образцов" in brief.content


def test_missing_source_and_advice(profile, monkeypatch):
    fake = dict(TASK, quote="совсем другое содержание")
    decision = {
        "s": 1,
        "text": "Назначить встречу",
        "quote": TEXT,
        "accepted": "Принято",
    }
    monkeypatch.setattr(
        draft47,
        "exchange",
        lambda _: reply(dict(RESULT, tasks=[fake], decisions=[decision])),
    )
    full, actions, _ = draft47.generate(SEGMENTS)
    assert not actions and actions.unverified_count == 1
    assert "Сверить статус" in full and "Решения для подтверждения" not in full


@pytest.mark.parametrize("mode", ["length", "bad", "truncated"])
def test_invalid_result(profile, monkeypatch, mode):
    r = reply()
    if mode == "length":
        r["choices"][0]["finish_reason"] = mode
    elif mode == "bad":
        r["choices"][0]["message"]["content"] = "{}"
    else:
        r["usage"]["prompt_tokens"] = 1
    monkeypatch.setattr(draft47, "exchange", lambda _: r)
    with pytest.raises(ai.ProcessingError):
        draft47.generate(SEGMENTS)


@pytest.mark.parametrize(
    "owner,due,gap,count",
    [
        ("", "завтра", 0, 1),
        ("Егор", "завтра", 0, 2),
        ("", "послезавтра", 0, 2),
        ("", "завтра", 40, 2),
    ],
)
def test_request_and_response(profile, monkeypatch, owner, due, gap, count):
    answer = f"Да, {owner} передам образец {due}."
    segments = SEGMENTS + [{"start": 15 + gap, "end": 18 + gap, "text": answer}]
    promise = dict(TASK, s=2, basis="promise", owner=owner, due=due, quote=answer)
    monkeypatch.setattr(
        draft47, "exchange", lambda _: reply(dict(RESULT, tasks=[TASK, promise]))
    )
    _, actions, sections = draft47.generate(segments)
    assert len(actions) == sections["action_items"].count(TASK["text"]) == count
    if count == 1:
        assert actions[0]["evidence"] == TEXT + " " + answer


def test_exact_single_pass_instructions():
    payload = draft47.request(SEGMENTS)
    prompt = payload["messages"][0]["content"].removesuffix(
        json.dumps([1, TEXT], ensure_ascii=False)
    )
    assert hashlib.sha256(prompt.encode()).hexdigest() == (
        "3f68e3b896fa1c73fa90f618556e01cbb13b6f5c70028062caaad9afa4686306"
    )
    assert payload["seed"] == 17 and payload["temperature"] == 0
    assert len(payload["messages"]) == 1


def test_direct_generation_disabled(monkeypatch):
    monkeypatch.delenv("MINUTES_DRAFT_PROFILE", raising=False)
    with pytest.raises(ai.ProcessingError, match="invalid_draft_profile"):
        draft47.generate(SEGMENTS)


def test_synthetic_request_is_identical_to_accepted_run():
    from scripts.ops.draft47_relay import REQUEST
    from scripts.ops.draft47_stage import SEGMENTS as stage_segments

    payload = draft47.request(stage_segments)
    assert (
        hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()
        == REQUEST
    )


@pytest.mark.parametrize("requested", [reports.DEFAULT_TYPES, ["tldr"]])
def test_full_profile(profile, monkeypatch, client, requested):
    monkeypatch.setenv("DRAFT47_FULL", "1")
    seg = SEGMENTS + [
        {"start": 4130, "end": 4133, "text": "Последний раздел закрыт после проверки."}
    ]
    detail = {
        "chapters": [{"s": i, "title": str(i), "text": "Тема"} for i in (1, 2)],
        "meanings": [
            {"s": 1, "quote": seg[1]["text"], "text": "Наблюдение"},
            {"s": 1, "quote": "Пять слов которых не было", "text": "Подмена"},
        ],
    }

    def respond(payload):
        assert payload["main"] == draft47.request(seg)
        assert payload["segments"] == seg
        return {"main": reply(), "outline": reply(detail)}

    monkeypatch.setattr(draft47, "exchange", respond)
    with Session.begin() as s:
        m = Meeting(title="Synthetic", recording="test", transcript=seg)
        s.add(m)
        s.flush()
        mid = m.id
        reports.enqueue(s, m, requested)
    assert worker.process_one() and not worker.process_one()
    with Session.begin() as s:
        from app.db import Action
        action = s.scalars(select(Action).where(Action.meeting_id == mid)).one()
        assert action.status == "draft" and action.evidence == TEXT
        assert action.owner is None and action.due_on is None
        assert action.text in s.scalar(select(MeetingReport.content).where(
            MeetingReport.meeting_id == mid, MeetingReport.template_id == "action_items"))
        m = s.get(Meeting, mid)
        reports.enqueue(s, m, reports.DEFAULT_TYPES)
        assert reports.state(s, mid)["status"] == "ready"
        rows = {
            r.template_id: r.content
            for r in s.scalars(select(MeetingReport))
            if r.status == "ready"
        }
        assert len({rows[t] for t in reports.DEFAULT_TYPES}) == 5
        for key in ("chapters", "key_meanings"):
            assert "01:08:50" in rows[key] and "Подмена" not in rows[key]
        assert not s.scalar(select(Outbox))
    assert len(client.get("/api/meetings/" + mid).json()["actions"]) == 1


@pytest.mark.parametrize(
    "bad", ["no_quote", "empty", "unknown", "duplicate", "truncated", "time"]
)
def test_full_profile_rejects_incomplete(profile, monkeypatch, bad):
    monkeypatch.setenv("DRAFT47_FULL", "1")
    chapter = {"s": 1, "title": "Образец", "text": "Тема"}
    detail = {
        "chapters": [chapter],
        "meanings": [{"s": 1, "quote": TEXT, "text": "Наблюдение"}],
    }
    seg = [SEGMENTS[0].copy()]
    if bad == "empty":
        detail["chapters"] = []
    if bad == "no_quote":
        detail["meanings"][0]["quote"] = "Не было в разговоре"
    if bad == "unknown":
        chapter["s"] = 100
    if bad == "duplicate":
        detail["chapters"].append(chapter)
    if bad == "time":
        seg[0]["end"] = float("inf")
    out = reply(detail)
    if bad == "truncated":
        out["choices"][0]["finish_reason"] = "length"
    monkeypatch.setattr(
        draft47, "exchange", lambda _: {"main": reply(), "outline": out}
    )
    with pytest.raises(ai.ProcessingError):
        draft47.generate(seg)


def test_no_legacy_fallback_after_bad_outline(profile, monkeypatch, client):
    monkeypatch.setenv("DRAFT47_FULL", "1")
    monkeypatch.setattr(
        draft47, "exchange", lambda _: {"main": reply(), "outline": reply({})}
    )
    with Session.begin() as s:
        m = Meeting(title="Synthetic", recording="test", transcript=SEGMENTS)
        s.add(m)
        s.flush()
        mid = m.id
        reports.enqueue(s, m, reports.DEFAULT_TYPES)
    assert worker.process_one()
    assert not reports.process_analysis_one(lambda: pytest.fail("legacy"))
    result = client.get("/api/meetings/" + mid).json()
    assert result["status"] == result["analysis"]["status"] == "failed"
    assert all(r["status"] == "failed" for r in result["analysis"]["reports"])
    assert not result["actions"]


def test_compact_chapters_keep_all_topics():
    segments = [
        {"start": i * 5, "end": i * 5 + 3, "text": TEXT if not i else str(i)}
        for i in range(22)
    ]
    chapters = [{"s": i + 1, "title": f"topic-{i}.", "text": "test"} for i in range(22)]
    sections = draft47.outline.render(
        segments,
        {"chapters": chapters, "meanings": [{"s": 1, "text": "test", "quote": TEXT}]},
    )
    result = sections["chapters"]
    assert len(result.split("\n\n")) == 13 and result.count("↳") == 10
    assert all(result.count(c["title"]) == 1 for c in chapters)
