"""Opt-in shared Telemost admission. Persist the destination before any remote POST."""

import asyncio
import hashlib
import json
import os
import re
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import httpx
from sqlalchemy import select, text

from app.db import RecorderRoute, RecordingImport, Session, now

LOCK = 90601011
BUSY = "Агент уже занят встречей"
CONFLICT = "Ключ запуска использован с другими параметрами"
UNKNOWN = "Не удалось подтвердить состояние записи"
TERMINAL = {"uploaded", "cancelled", "failed", "partial_saved"}


def size():
    value = os.getenv("MINUTES_RECORDERS", "1")
    if value not in ("1", "4"):
        raise ValueError("invalid_recorder_count")
    return int(value)


def url(slot):
    if slot not in range(1, 5):
        raise ValueError("unknown_slot")
    return "http://telemost-agent" + (f"-{slot}" if slot != 1 else "") + ":8090"


def slot_for(s, sid):
    if size() == 1:
        return 1
    row = s.get(RecorderRoute, sid)
    # Pre-pool sessions live on the original recorder.
    return row.slot if row else 1


def occupied(s):
    return list(
        s.scalars(select(RecorderRoute).where(RecorderRoute.active).order_by(RecorderRoute.slot))
    )


def error(status, detail=UNKNOWN):
    return httpx.Response(status, json={"detail": detail})


def reserve(sid, body, available):
    key = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    room = hashlib.sha256(urlsplit(body["url"].strip()).path.encode()).hexdigest()
    with Session.begin() as s:
        s.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK})
        prior = s.get(RecorderRoute, sid)
        if prior:
            return (prior, False) if prior.fingerprint == key else (None, False)
        used = occupied(s)
        if any(r.room == room for r in used):
            return error(409, "Встреча уже записывается или ожидает подтверждения"), False
        free = available - {r.slot for r in used}
        if not free:
            return error(409, BUSY) if len(used) == size() else error(503), False
        row = RecorderRoute(session_id=sid, slot=min(free), room=room, fingerprint=key, active=True)
        s.add(row)
        return row, True


def observe(slot, state):
    if (
        not isinstance(state, dict)
        or state.get("status") not in TERMINAL
        or state.get("recovery_pending")
    ):
        return
    with Session.begin() as s:
        row = s.get(RecorderRoute, state["id"], with_for_update=True)
        if not row or row.slot != slot or not row.active:
            return
        if state["status"] == "uploaded":
            receipt = s.get(RecordingImport, row.session_id)
            if not receipt or receipt.meeting_id != state.get("meeting_id"):
                return
        row.active = False
        row.finished_at = now()


async def call(client, slot, method, path, body=None):
    try:
        return await client.request(method, url(slot) + path, json=body)
    except httpx.RequestError:
        return error(503)


async def lookup(client, row):
    response = await call(client, row.slot, "GET", "/sessions/" + row.session_id)
    if response.status_code != 200:
        return error(503)
    try:
        state = response.json()
    except ValueError:
        return error(503)
    if not isinstance(state, dict) or state.get("id") != row.session_id:
        return error(503)
    observe(row.slot, state)
    return response


async def start(client, body):
    body = dict(body or {})
    if body.get("recording_authorized") is not True:
        return error(422, "Подтвердите разрешение на запись")
    try:
        sid = (
            str(UUID(body["command_key"])) if body.get("command_key") is not None else str(uuid4())
        )
        body["command_key"] = sid
        if not isinstance(body.get("url"), str) or not re.fullmatch(
            r"https://telemost\.yandex\.(ru|com)/j/[A-Za-z0-9_-]{8,128}", body["url"].strip()
        ):
            return error(422, "Проверьте ссылку Телемоста")
    except (ValueError, TypeError, AttributeError):
        return error(422, "Некорректный идентификатор сессии")
    with Session() as s:
        old = occupied(s)
    await asyncio.gather(*(lookup(client, r) for r in old))

    async def probe(i):
        response = await call(client, i, "GET", "/capacity")
        if response.status_code == 200:
            try:
                status = response.json()
            except ValueError:
                return None
            if (
                isinstance(status, dict)
                and type(status.get("slot")) is int
                and status["slot"] == i
                and status.get("idle") is True
            ):
                return i
        return None

    available = set(await asyncio.gather(*(probe(i) for i in range(1, size() + 1)))) - {None}
    route, fresh = reserve(sid, body, available)
    if route is None:
        return error(409, CONFLICT)
    if isinstance(route, httpx.Response):
        return route
    if not fresh:
        prior = await lookup(client, route)
        if prior.status_code != 200:
            return prior
        return httpx.Response(202, json=prior.json())
    response = await call(client, route.slot, "POST", "/sessions", body)
    if response.status_code == 422:
        # The recorder rejects invalid starts before admission. A timeout, 409 or
        # lost ACK is not such evidence and must keep the original reservation.
        with Session.begin() as s:
            row = s.get(RecorderRoute, sid, with_for_update=True)
            row.active = False
            row.finished_at = now()
        return response
    if response.status_code != 202:
        return error(503)
    state = response.json()
    if not isinstance(state, dict) or state.get("id") != sid:
        return error(503)
    return response


async def dispatch(client, method, path, body=None):
    try:
        return await _dispatch(client, method, path, body)
    except (ValueError, TypeError, KeyError):
        return error(503)


async def _dispatch(client, method, path, body=None):
    if path == "/sessions":
        if method == "POST":
            return await start(client, body)
        replies = await asyncio.gather(
            *(call(client, i, "GET", path) for i in range(1, size() + 1))
        )
        states = []
        seen = set()
        with Session() as s:
            active = {r.session_id: r.slot for r in occupied(s)}
        for i, response in enumerate(replies, 1):
            if response.status_code != 200:
                continue
            for state in response.json():
                sid = state["id"]
                if sid in seen:
                    return error(503)
                seen.add(sid)
                if sid in active:
                    if active[sid] != i:
                        return error(503)
                    observe(i, state)
                states.append(state)
        if all(r.status_code != 200 for r in replies):
            return error(503)
        return httpx.Response(200, json=sorted(states, key=lambda x: x["created_at"], reverse=True))
    sid = path.split("/")[2]
    with Session() as s:
        route = s.get(RecorderRoute, sid)
    if route and path == "/sessions/" + sid and method == "GET":
        return await lookup(client, route)
    slot = route.slot if route else 1
    response = await call(client, slot, method, path, body)
    if response.status_code in (200, 202) and not path.endswith("/preview"):
        state = response.json()
        if not isinstance(state, dict) or state.get("id") != sid:
            return error(503)
        observe(slot, state)
    return response
