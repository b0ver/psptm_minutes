"""One synthetic scenario in the disposable, loopback-only staging project."""

import os
import sys

import httpx
from sqlalchemy import func, select

from app import draft47, reports, telegram_results
from app.db import (
    Meeting,
    MeetingReport,
    Outbox,
    Session,
    TelegramEvent,
    TelegramResource,
    TelegramUser,
)

SAMPLE = [
    "Обсудим оформление учебной выставки. Есть варианты синего и зеленого стенда.",
    "Решили выбрать синий стенд для выставки. Зеленый вариант отклоняем.",
    "Согласен, оставляем синий стенд.",
    "Лена, пришли, пожалуйста, смету Олегу до среды.",
    "Хорошо, пришлю смету Олегу до среды.",
    "Можно было бы заказать еще и плакаты, но это пока только совет. Плакаты не заказываем.",
]
SEGMENTS = [{"start": n * 4, "end": n * 4 + 4, "text": t} for n, t in enumerate(SAMPLE)]


def main():
    if not (
        os.environ.get("MINUTES_ENV") == "staging"
        and os.environ.get("DB_HOST") == "127.0.0.1"
        and os.environ.get("TELEGRAM_ENABLED") == "0"
        and not sys.flags.optimize
    ):
        raise SystemExit("stage_only")
    (mode,) = sys.argv[1:]
    if mode == "seed":
        with Session.begin() as s:
            assert not s.scalar(select(func.count()).select_from(Meeting))
            m = Meeting(title="Synthetic staging", recording="unused", transcript=SEGMENTS)
            s.add(m)
            s.flush()
            reports.enqueue(s, m, ["tldr"])
            s.add(TelegramUser(user_id="101", chat_id="101"))
            s.flush()
            s.add(TelegramResource(kind="meeting", resource_id=m.id, user_id="101"))
        print("seeded")
        return
    if mode == "legacy":
        assert not draft47.enabled()
    else:
        assert mode == "check" and draft47.enabled()
    with Session.begin() as s:
        m = s.scalars(select(Meeting)).one()
        assert m.status == "ready" and m.transcript == SEGMENTS
        assert reports.state(s, m.id)["status"] == "ready"
        rows = list(s.scalars(select(MeetingReport)))
        assert len(rows) == 4 and all(r.status == "ready" and r.content for r in rows)
        assert {r.template_id for r in rows} == {
            "tldr", "protocol", "meeting_notes", "action_items"
        }
        event = TelegramEvent(
            user_id="101", method="brief", payload={"meeting_id": m.id, "session_id": None}
        )
        assert "Черновик" in telegram_results.outgoing(s, event)["text"]
        event.user_id = "202"
        try:
            telegram_results.outgoing(s, event)
        except ValueError as exc:
            assert str(exc) == "access"
        else:
            raise AssertionError("owner_leak")
        mid = m.id
        assert s.scalar(select(func.count()).select_from(Outbox)) == int(mode == "legacy")
    with httpx.Client(base_url="http://127.0.0.1:8080", trust_env=False) as api:
        result = api.get("/api/meetings/" + mid).raise_for_status().json()
        assert "смет" in result["minutes"].lower()
        actions = result["actions"]
        assert actions and all("плакат" not in a["text"].lower() for a in actions)
        (action,) = [a for a in actions if "смет" in a["text"].lower()]
        if mode == "legacy":
            assert action["status"] == "approved"
            print("rollback_profile_and_readback_ok")
            return
        assert all(
            a["status"] == "draft" and a["owner"] is None and a["due_on"] is None for a in actions
        )
        path = "/api/actions/" + action["id"]
        edit = (
            api.patch(path, json={"version": 1, "text": "Проверить смету", "owner": "Тест"})
            .raise_for_status()
            .json()
        )
        assert edit["version"] == 2
        assert api.post(path + "/approve", json={"version": 1}).status_code == 409
        for _ in range(2):
            assert (
                api.post(path + "/approve", json={"version": 2}).raise_for_status().json()["status"]
                == "approved"
            )
    with Session() as s:
        assert s.scalar(select(func.count()).select_from(Outbox)) == 1
    print("ready owner_isolation draft edit conflict approve idempotent", len(actions))


if __name__ == "__main__":
    main()
