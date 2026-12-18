"""Loopback HTTP Bot API contract test in a disposable, offline worker namespace."""

import json
import os
import sys
import time
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
from draft47_stage import SEGMENTS
from sqlalchemy import select

from app import draft47, reports, telegram_ui
from app.db import Meeting, RecordingImport, Session, TelegramCard, TelegramCommand
from app.telegram import Telegram, dispatch_interface, poll_interface

ALLOWED = {"101", "202"}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        method = self.path.split("/")[-1]
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        result = {"message_id": len(self.server.sent) + 10}
        if method == "sendDocument":
            mail = BytesParser().parsebytes(
                b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + raw
            )
            payload = {
                p.get_param("name", header="content-disposition"): p.get_payload(
                    decode=True
                ).decode()
                for p in mail.get_payload()
            }
        else:
            payload = json.loads(raw)
        if method == "getUpdates":
            result = self.server.updates
            self.server.updates = []
        elif method == "answerCallbackQuery":
            result = True
        self.server.sent.append((method, payload))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"ok": True, "result": result}).encode())


def run(bot, server):
    def drain():
        for _ in range(20):
            if not dispatch_interface(bot, ALLOWED):
                return
        raise AssertionError("event_loop")

    def enter(n, data=None, uid=101):
        msg = {
            "message_id": 12,
            "from": {"id": uid},
            "text": "https://telemost.yandex.ru/j/synthetic_101",
            "chat": {"id": uid, "type": "private"},
        }
        update = {"update_id": n, "message": msg}
        if data:
            update = {
                "update_id": n,
                "callback_query": {"message": msg, "from": {"id": uid}, "id": str(n), "data": data},
            }
        server.updates = [update]
        poll_interface(bot, False, ALLOWED)
        assert not server.updates
        drain()

    def button(prefix):
        return next(
            key["callback_data"]
            for method, p in reversed(server.sent)
            if method in ("sendMessage", "editMessageText")
            for row in p.get("reply_markup", {}).get("inline_keyboard", [])
            for key in row
            if key["callback_data"].startswith(prefix)
        )

    with Session() as s:
        assert not s.scalar(select(Meeting)) and not s.scalar(select(TelegramCommand))
    enter(1)
    launch = button("v2:launch:")
    enter(2, launch)
    enter(3, launch)
    with Session.begin() as s:
        cmd = s.scalars(select(TelegramCommand)).one()
        assert cmd.body["analysis_types"] == ["tldr"] and cmd.body["recording_authorized"]
        cmd.status = "done"
        sid = cmd.id
        m = Meeting(title="Synthetic staging", recording="unused", transcript=SEGMENTS)
        s.add(m)
        s.flush()
        mid = m.id
        reports.enqueue(s, m, ["tldr"])
        s.add(
            RecordingImport(
                session_id=sid,
                meeting_id=mid,
                complete=True,
                request_sha256="1" * 64,
                recording_sha256="0" * 64,
            )
        )
        s.get(TelegramCard, sid).snapshot = {"id": sid, "status": "uploaded", "meeting_id": mid}
    print("synthetic_import_ok", flush=True)
    until = time.monotonic() + 615
    while time.monotonic() < until:
        with Session() as s:
            state = s.get(Meeting, mid).status
            if state == "ready":
                break
            assert state != "failed"
        time.sleep(0.5)
    else:
        raise TimeoutError
    start = len(server.sent)
    telegram_ui.watch_cards(None)
    drain()
    telegram_ui.watch_cards(None)
    drain()
    brief, options = [p for method, p in server.sent[start:] if method == "sendMessage"]
    assert brief["chat_id"] == options["chat_id"] == "101"
    assert brief["text"].startswith("Краткий итог · Черновик") and "reply_markup" not in brief
    assert "reply_markup" in options
    print("brief_then_options_ok", flush=True)
    ask = button(f"v2:ask:{mid}:action_items")
    enter(4, ask, 202)
    assert not any(method == "sendDocument" for method, p in server.sent)
    enter(5, ask)
    enter(5, ask)
    enter(6, ask)
    docs = [p for method, p in server.sent if method == "sendDocument"]
    (doc,) = docs
    assert (
        doc["chat_id"] == "101"
        and "смет" in doc["document"].lower()
        and "плакат" not in doc["document"].lower()
    )
    assert sum(method == "answerCallbackQuery" for method, p in server.sent) == 5
    with Session() as s:
        assert s.scalars(select(TelegramCommand)).one().id == sid
        assert s.scalars(select(Meeting)).one().id == mid
    print(
        "loopback_bot_api_ok duplicate_launch duplicate_update duplicate_click foreign_denied documents=1"
    )


def main():
    if not (
        draft47.enabled()
        and os.getenv("DB_HOST") == "127.0.0.1"
        and os.getenv("TELEGRAM_ENABLED") == "0"
        and not sys.flags.optimize
    ):
        sys.exit("stage_only")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.sent = []
        server.updates = []
        Thread(target=server.serve_forever, daemon=True).start()
        bot = Telegram("synthetic")
        bot.client.close()
        with httpx.Client(
            base_url=f"http://127.0.0.1:{server.server_port}/botstage/", trust_env=False
        ) as client:
            bot.client = client
            try:
                run(bot, server)
            finally:
                server.shutdown()


if __name__ == "__main__":
    main()
