"""Private, network-free routing and import acceptance using the test PostgreSQL."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, text

from app import calendar_service, worker
from app import recorder_pool as pool
from app.db import Meeting, RecorderRoute, RecordingImport, Session, engine


def command(i):
    return {
        "url": f"https://telemost.yandex.ru/j/synthetic_{i}",
        "command_key": str(uuid4()),
        "recording_authorized": True,
    }


@pytest.fixture
def agents(monkeypatch):
    monkeypatch.setenv("MINUTES_RECORDERS", "4")
    states = {i: {} for i in range(1, 5)}
    original = httpx.AsyncClient

    def reply(req):
        slot = next(
            i
            for i in states
            if pool.url(i) == str(req.url).split("/sessions")[0].split("/capacity")[0]
        )
        rows = states[slot]
        if rows is None:
            raise httpx.ConnectError("offline")
        path = req.url.path
        if path == "/capacity":
            return httpx.Response(
                200,
                json={
                    "slot": slot,
                    "idle": all(v["status"] in pool.TERMINAL for v in rows.values()),
                },
            )
        if path == "/sessions":
            if req.method == "GET":
                return httpx.Response(200, json=list(rows.values()))
            sid = json.loads(req.content)["command_key"]
            assert sid not in rows
            assert not any(v["status"] == "recording" for v in rows.values())
            rows[sid] = {"id": sid, "status": "recording", "created_at": slot}
            return httpx.Response(202, json=rows[sid])
        sid = path.split("/")[2]
        if sid not in rows:
            return httpx.Response(404, json={})
        if path.endswith("/stop"):
            rows[sid]["status"] = "stopping"
        return httpx.Response(202 if req.method == "POST" else 200, json=rows[sid])

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(reply), **kw)
    )
    return states


URL = "/api/telemost/sessions"


def test_four_channels_then_stop_and_reuse(agents, client):
    bodies = [command(i) for i in range(5)]
    for body in bodies[:3]:
        assert client.post(URL, json=body).status_code == 202
    assert (
        asyncio.run(calendar_service.agent_request("POST", "/sessions", bodies[3])).status_code
        == 202
    )
    assert client.post(URL, json=bodies[4]).status_code == 409
    assert len(client.get(URL).json()) == 4
    sid = bodies[2]["command_key"]
    assert client.post(URL + "/" + sid + "/stop").status_code == 202
    assert agents[3][sid]["status"] == "stopping"
    assert sum(next(iter(a.values()))["status"] == "recording" for a in agents.values()) == 3
    assert client.post(URL, json=bodies[4]).status_code == 409
    agents[3][sid]["status"] = "cancelled"
    assert client.post(URL, json=bodies[4]).status_code == 202
    assert client.get(URL + "/" + sid).json()["status"] == "cancelled"
    assert bodies[4]["command_key"] in agents[3]


def test_replay_conflict_and_unknown(agents, client):
    body = command(1)
    sid = body["command_key"]
    for _ in range(2):
        assert client.post(URL, json=body).json()["id"] == sid
    assert client.post(URL, json=dict(body, title="changed")).status_code == 409
    assert client.post(URL, json=command(1)).status_code == 409
    agents[1].clear()
    assert client.post(URL, json=body).status_code == 503
    assert client.get(URL + "/" + sid).status_code == 503
    assert client.post(URL, json=command(1)).status_code == 409
    assert sum(map(len, agents.values())) == 0


def test_missing_recorder_and_uncertain_import(agents, client):
    agents[2] = None
    first = command(1)
    client.post(URL, json=first)
    agents[1][first["command_key"]]["status"] = "upload_uncertain"
    for i in (2, 3):
        assert client.post(URL, json=command(i)).status_code == 202
    assert client.post(URL, json=command(4)).status_code == 503
    assert len(client.get(URL).json()) == 3


@pytest.mark.parametrize("same_room", [True, False])
def test_atomic_claims(agents, same_room):
    def submit(i):
        b = command(1 if same_room else i)
        return pool.reserve(b["command_key"], b, set(range(1, 5)))[1]

    with ThreadPoolExecutor(8) as executor:
        assert sum(executor.map(submit, range(12))) == (1 if same_room else 4)
    with Session() as s:
        rows = pool.occupied(s)
        assert len({r.slot for r in rows}) == len(rows)


def test_four_imports_one_worker(agents, client):
    bodies = [command(i) for i in range(4)]
    for body in bodies:
        assert client.post(URL, json=body).status_code == 202
    for i, body in enumerate(bodies, 1):
        sid = body["command_key"]
        agents[i][sid].update(status="uploaded", meeting_id="unconfirmed")
    assert client.post(URL, json=command(9)).status_code == 409
    for i, body in enumerate(bodies, 1):
        sid = body["command_key"]

        def upload(sid=sid, i=i):
            return client.post(
                "/api/meetings",
                data={"title": "synthetic", "import_session": sid},
                files={"recording": ("fixture.wav", str(i).encode())},
            ).json()["id"]

        mid = upload()
        assert upload() == mid
        agents[i][sid]["meeting_id"] = mid
    assert client.post(URL, json=command(9)).status_code == 202
    seen = []

    def transcribe(path):
        seen.append(path.read_text())
        return [{"start": 0, "end": 1, "text": "synthetic"}]

    with engine.connect() as conn:
        assert conn.scalar(text("SELECT pg_try_advisory_lock(90601008)"))
        try:
            worker.main()  # second process must return immediately
            while worker.process_one(transcribe, lambda transcript: ("draft", []), conn):
                pass
        finally:
            conn.execute(text("SELECT pg_advisory_unlock(90601008)"))
    assert seen == ["1", "2", "3", "4"]
    with Session() as s:
        assert len(list(s.scalars(select(RecordingImport)))) == 4
        assert list(s.scalars(select(Meeting.status))) == ["ready"] * 4
        assert len(list(s.scalars(select(RecorderRoute)))) == 5


def test_import_mismatch_and_explicit_recovery(agents, client):
    body = command(1)
    sid = body["command_key"]
    client.post(URL, json=body)
    agents[1][sid].update(status="uploaded", meeting_id="other")
    with Session.begin() as s:
        m = Meeting(title="fixture", recording="test.wav")
        s.add(m)
        s.flush()
        mid = m.id
        s.add(
            RecordingImport(
                session_id=sid,
                meeting_id=mid,
                recording_sha256="0" * 64,
                request_sha256="1" * 64,
                complete=True,
            )
        )
    client.get(URL + "/" + sid)
    assert client.post(URL, json=command(1)).status_code == 409
    agents[1][sid]["meeting_id"] = mid
    client.get(URL + "/" + sid)
    assert client.post(URL, json=command(1)).status_code == 202


def test_disabled_and_invalid_config(monkeypatch):
    monkeypatch.delenv("MINUTES_RECORDERS", raising=False)
    assert pool.size() == 1
    monkeypatch.setenv("MINUTES_RECORDERS", "5")
    with pytest.raises(ValueError):
        pool.size()


def test_additive_schema_in_isolated_namespace():
    from pathlib import Path

    from sqlalchemy import inspect

    ddl = Path("/app/scripts/ops/migrations/four_recorders.sql").read_text()
    with engine.connect() as conn:
        with conn.begin():
            conn.exec_driver_sql("CREATE SCHEMA pool_migration_test")
            conn.exec_driver_sql("SET LOCAL search_path TO pool_migration_test")
            for sql in ddl.split("BEGIN;", 1)[1].split("COMMIT;")[0].split(";"):
                if sql.strip():
                    conn.exec_driver_sql(sql)
            inspector = inspect(conn)
            columns = inspector.get_columns("recorder_routes", schema="pool_migration_test")
            assert {c["name"] for c in columns} == set(RecorderRoute.__table__.columns.keys())
            indexes = inspector.get_indexes("recorder_routes", schema="pool_migration_test")
            assert {i["name"] for i in indexes if i["unique"]} == {
                "one_active_slot",
                "one_active_room",
            }
            conn.rollback()
        assert not inspect(conn).has_schema("pool_migration_test")


def test_unapproved_command_never_reserves(agents, client):
    assert client.post(URL, json=dict(command(1), recording_authorized=False)).status_code == 422
    with Session() as s:
        assert not pool.occupied(s)


def test_lost_start_ack_reconciles_without_resending(monkeypatch, agents, client):
    body = command(1)
    original = pool.call
    posts = []

    async def lose_reply(c, slot, method, path, body=None):
        response = await original(c, slot, method, path, body)
        if method == "POST" and path == "/sessions":
            posts.append(slot)
            return pool.error(503)
        return response

    monkeypatch.setattr(pool, "call", lose_reply)
    assert client.post(URL, json=body).status_code == 503
    assert client.post(URL, json=body).json()["id"] == body["command_key"]
    assert posts == [1]
