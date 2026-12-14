"""Loopback-only three-image upgrade drill. No credentials or external endpoints."""

import hashlib
import os
import socket
import sys
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID

import httpx
import uvicorn

if (
    sys.flags.optimize
    or set(os.listdir("/sys/class/net")) != {"lo"}
    or os.getenv("DB_HOST") != "127.0.0.1"
    or os.getenv("DATA_DIR") != "/data"
):
    raise SystemExit("not_isolated")
role, n = sys.argv[1], int(sys.argv[2])
if role == "agent":
    import service

    async def record(sid):
        try:
            service.persist(sid, status="recording", recording_started_at=time.time())
            await service.stops[sid].wait()
            path = service.DATA / sid / "marker.wav"
            with wave.open(str(path), "wb") as f:
                f.setparams((1, 2, 16000, 0, "NONE", "none"))
                f.writeframes(bytes([int(UUID(sid)) % 256, 10]) * 32000)
            await service.import_recording(sid, path)
        finally:
            service.stops.pop(sid, None)
            service.tasks.pop(sid, None)

    service.run = record
    uvicorn.run(
        service.app,
        host=f"127.0.0.{n + 1}",
        port=8090,
        access_log=False,
        log_level="critical",
    )
    sys.exit()

from sqlalchemy import select, text

from app import db, reports

if role == "api":
    from app import api

    # Map Compose service names to separate loopback addresses in this namespace.
    names = {
        "telemost-agent" + (f"-{i}" if i > 1 else ""): f"127.0.0.{i + 1}"
        for i in range(1, 5)
    }
    resolve = socket.getaddrinfo

    def resolve_slot(host, *args, **kwargs):
        return resolve(
            names.get(host.decode() if isinstance(host, bytes) else host, host),
            *args,
            **kwargs,
        )

    socket.getaddrinfo = resolve_slot
    uvicorn.run(
        api.app, host="127.0.0.1", port=8080, access_log=False, log_level="critical"
    )
    sys.exit()


class Draft:
    def chat(self, system, user, spec=None):
        if not spec:
            return "# Synthetic draft"
        facts = {
            k: "Синтетическая встреча" if k == "summary" else []
            for k in reports.schema("facts")["properties"]
        }
        if "meeting_summary" in spec.get("properties", {}):
            facts.update(
                meeting_summary="Синтетическая встреча",
                meeting_goal=None,
                main_idea=None,
            )
        return facts

    def close(self):
        pass


def sid(i):
    return str(UUID(int=i, version=4))


if role == "drain":
    from app import worker
    from app.media import decode_local

    def recognize(path):
        assert len(decode_local(path)) == 32000
        return [{"start": 1, "end": 2, "text": "Синтетическая встреча"}]

    with (
        db.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn,
        db.engine.connect() as competitor,
    ):
        lock = text("select pg_try_advisory_lock(90601008)")
        assert conn.scalar(lock)
        for i in range(n):
            assert not competitor.scalar(lock)
            assert worker.process_one(recognize, lambda t: ("draft", []), conn)
        assert not worker.process_one(recognize, lambda t: ("draft", []), conn)
        assert conn.scalar(text("select pg_advisory_unlock(90601008)"))
    print("serial_queue_drained", n)
    sys.exit()

with httpx.Client(base_url="http://127.0.0.1:8080", timeout=12, trust_env=False) as c:
    route = "/api/telemost/sessions"
    if role == "write":
        ids = [sid(i) for i in range(2, 6)] if n == 4 else [sid(n)]

        def start(key):
            return c.post(
                route,
                json={
                    "command_key": key,
                    "url": "https://telemost.yandex.ru/j/fixture_" + key,
                    "recording_authorized": True,
                },
            ).status_code

        with ThreadPoolExecutor(4) as threads:
            assert list(threads.map(start, ids)) == [202] * len(ids)
            if n == 4:
                assert start(sid(7)) == 409

            def states(expected):
                for _ in range(40):
                    if all(
                        c.get(f"{route}/{key}").raise_for_status().json()["status"]
                        == expected
                        for key in ids
                    ):
                        return
                    time.sleep(0.25)
                raise AssertionError("missing_" + expected)

            states("recording")
            assert list(
                threads.map(lambda key: c.post(f"{route}/{key}/stop").status_code, ids)
            ) == [202] * len(ids)
            states("uploaded")
        print("uploaded", len(ids))
    elif role == "reports":
        for _ in range(n):
            assert reports.process_analysis_one(Draft)
        assert not reports.process_analysis_one(Draft)
    elif role == "check":
        with db.Session() as s:
            rows = s.scalars(select(db.RecordingImport)).all()
            assert len(rows) == len({r.recording_sha256 for r in rows}) == n
            assert len(c.get("/api/meetings").raise_for_status().json()) == n
            if hasattr(db, "RecorderRoute"):
                routes = s.scalars(select(db.RecorderRoute)).all()
                assert {r.slot for r in routes} == {1, 2, 3, 4} and all(
                    not r.active for r in routes
                )
            for i in range(1, n + 1):
                rec = s.get(db.RecordingImport, sid(i))
                m = s.get(db.Meeting, rec.meeting_id)
                assert rec.complete and m.status == "ready" and m.attempts == 1
                assert (
                    hashlib.sha256(
                        (Path("/data/recordings") / m.recording).read_bytes()
                    ).hexdigest()
                    == rec.recording_sha256
                )
                detail = c.get("/api/meetings/" + m.id).raise_for_status().json()
                assert detail["transcript"] and detail["analysis"]["status"] == "ready"
                items = detail["analysis"]["reports"]
                assert len(items) == 5 and all(
                    r["status"] == "ready" and r["content"] for r in items
                )
        print("verified", n, "meetings", 5 * n, "reports")
    else:
        raise SystemExit("unknown_phase")
