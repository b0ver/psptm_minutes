"""Simultaneous offline Chrome captures, followed by serial tone identification."""

import hashlib
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID

import httpx
import numpy as np
from sqlalchemy import select, text

from app import worker
from app.db import Meeting, RecorderRoute, RecordingImport, Session, engine
from app.media import decode_local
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

path = "/api/telemost/sessions"
commands = [
    {
        "url": f"https://telemost.yandex.ru/j/fixture_{i}",
        "command_key": str(UUID(int=i + 1, version=4)),
        "recording_authorized": True,
        "analysis_types": ["tldr"],
    }
    for i in range(5)
]
ids = {b["command_key"] for b in commands[:4]}


def wait(client, expected):
    deadline = time.monotonic() + 70
    while time.monotonic() < deadline:
        rows = client.get(path).raise_for_status().json()
        assert {r["id"] for r in rows} == ids
        if all(r["status"] == expected for r in rows):
            return rows
        if any(r["status"] == "failed" for r in rows):
            break
        time.sleep(1)
    print([(r["status"], r.get("error_code")) for r in rows])
    raise RuntimeError("state_timeout")


with (
    httpx.Client(base_url="http://127.0.0.1:8080", timeout=20, trust_env=False) as client,
    ThreadPoolExecutor(4) as threads,
):
    if sys.argv[1] == "start":
        assert client.get(path).raise_for_status().json() == []
        starts = list(threads.map(lambda b: client.post(path, json=b).status_code, commands[:4]))
        print("starts", starts)
        assert starts == [202] * 4
        before = wait(client, "recording")
        assert client.post(path, json=commands[4]).status_code == 409
        assert client.post(path, json=commands[0]).json()["id"] == commands[0]["command_key"]
        print("four_recording fifth_rejected replay_ok")
        sys.exit(0)
    assert sys.argv[1] == "resume"
    before = wait(client, "recording")
    assert client.post(path, json=commands[0]).json()["id"] == commands[0]["command_key"]
    assert client.post(path, json=commands[4]).status_code == 409
    print("routes_after_restart_ok")
    time.sleep(12)
    after = wait(client, "recording")
    initial = {r["id"]: r["chunks"] or 0 for r in before}
    print("chunks", [r["chunks"] for r in after])
    assert all(
        r["camera_off"] and r["recording_started_at"] and r["chunks"] > initial[r["id"]]
        for r in after
    )
    remaining = ids
    if os.getenv("FOUR_DEPARTURE") == "1":
        with Session() as s:
            slots = {r.slot: r.session_id for r in s.scalars(select(RecorderRoute))}
        remaining = ids - {slots[1]}
        deadline = time.monotonic() + 155
        returned = False
        while True:
            states = {r["id"]: r for r in client.get(path).raise_for_status().json()}
            assert set(states) == ids
            first, second, third, fourth = [states[slots[i]] for i in range(1, 5)]
            assert all(states[sid]["status"] == "recording" for sid in remaining)
            assert all(r["auto_leave_enabled"] for r in states.values())
            assert not third["seen_other"] and third["alone_seconds"] == 0
            if (
                time.time() - second["recording_started_at"] > 80
                and second["occupancy"] == "occupied"
            ):
                returned = True
            if first["status"] == "uploaded":
                assert first["end_reason"] == "known_empty_120s" and first["alone_seconds"] >= 120
                assert returned and 0 < second["alone_seconds"] < 80
                assert fourth["occupancy"] == "unknown" and fourth["alone_seconds"] == 0
                print(
                    "auto_left",
                    first["alone_seconds"],
                    "return_reset",
                    second["alone_seconds"],
                    "waiting_and_unknown_stay",
                )
                break
            assert time.monotonic() < deadline, [
                (r["status"], r["occupancy"], r["alone_seconds"]) for r in states.values()
            ]
            time.sleep(2)
    stops = list(threads.map(lambda sid: client.post(f"{path}/{sid}/stop").status_code, remaining))
    assert stops == [202] * len(remaining)
    rows = wait(client, "uploaded")
    print("uploaded", len(rows))
    assert all(
        r["recording_complete"]
        and r["capture_discontinuities"] == 0
        and r["native_files_saved"] == r["native_files_expected"] == 1
        for r in rows
    )

expected = {}
with Session() as s:
    routes = list(s.scalars(select(RecorderRoute)))
    assert len(routes) == 4 and {r.slot for r in routes} == {1, 2, 3, 4}
    receipts = list(s.scalars(select(RecordingImport)))
    assert len(receipts) == len({r.recording_sha256 for r in receipts}) == 4
    for route in routes:
        assert not route.active and route.session_id in ids
        receipt = s.get(RecordingImport, route.session_id)
        m = s.get(Meeting, receipt.meeting_id)
        assert m.status == "queued" and receipt.complete
        audio = DATA_DIR / "recordings" / m.recording
        assert hashlib.sha256(audio.read_bytes()).hexdigest() == receipt.recording_sha256
        expected[m.id] = str(300 * route.slot)
    assert len(expected) == 4


def identify(audio):
    signal = decode_local(audio)
    assert len(signal) >= 16000 * 11.5
    middle = signal[4000:-4000]
    short = middle[: len(middle) // 800 * 800].reshape(-1, 800)
    assert np.min(np.sqrt(np.mean(short**2, axis=1))) > 0.01
    frames = middle[: len(middle) // 4000 * 4000].reshape(-1, 4000)
    spectrum = np.abs(np.fft.rfft(frames * np.hanning(4000)))
    peak = spectrum.argmax(axis=1) * 4
    hz = int(peak[0])
    assert hz in (300, 600, 900, 1200) and np.all(peak == hz)
    ratio = np.max(
        spectrum[:, [n // 4 for n in (300, 600, 900, 1200) if n != hz]] / spectrum[:, [hz // 4]]
    )
    print(
        "tone_hz",
        hz,
        "seconds",
        round(len(signal) / 16000, 2),
        "windows",
        len(peak),
        "other_db",
        round(20 * np.log10(max(ratio, 1e-12)), 1),
    )
    assert ratio < 0.01
    return [{"text": str(hz), "start": 0, "end": len(signal) / 16000}]


with (
    engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn,
    engine.connect() as competitor,
):
    lock = text("SELECT pg_try_advisory_lock(90601008)")
    assert conn.scalar(lock)
    for i in range(5):
        assert not competitor.scalar(lock)
        assert worker.process_one(identify, lambda t: ("fixture", []), conn) == (i < 4)
    assert conn.scalar(text("SELECT pg_advisory_unlock(90601008)"))
with Session() as s:
    meetings = list(s.scalars(select(Meeting)))
    assert len(meetings) == 4 and all(
        m.status == "ready" and m.attempts == 1 and m.transcript[0]["text"] == expected[m.id]
        for m in meetings
    )
print("four_imports_serial_tone_check_ok")
