"""Four independent recorder processes. Only browser capture and AI are synthetic."""

import hashlib
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from app.db import Meeting, RecorderRoute, RecordingImport, Session
from app.settings import DATA_DIR

AGENT = """
import os, wave, struct, math, time, uvicorn
from integrations.telemost import service as agent
async def synthetic_capture(sid):
    try:
        agent.persist(sid,status='recording',recording_started_at=time.time())
        await agent.stops[sid].wait()
        slot=int(os.environ['MINUTES_SLOT'])
        path=agent.DATA/sid/'marker.wav'
        with wave.open(str(path),'wb') as audio:
            audio.setparams((1,2,16000,0,'NONE','none'))
            audio.writeframes(b''.join(struct.pack('<h', int(5000*math.sin(2*math.pi*slot*220*i/16000))) for i in range(16000)))
        await agent.import_recording(sid,path)
    finally:
        agent.tasks.pop(sid,None)
        agent.stops.pop(sid,None)
agent.run=synthetic_capture
uvicorn.run(agent.app,fd=int(os.environ['SOCKET']),log_level='critical',access_log=False)
"""

API = """
import os,uvicorn
from app import api,recorder_pool
ports=os.environ['PORTS'].split(',')
recorder_pool.url=lambda i:'http://127.0.0.1:'+ports[i-1]
uvicorn.run(api.app,fd=int(os.environ['SOCKET']),log_level='critical',access_log=False)
"""


@pytest.mark.parametrize("interrupt", [False, True])
def test_concurrent_recorders(tmp_path, interrupt):
    with ExitStack() as stack:

        def spawn(code, **env):
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

            def launch(**extra):
                fd = sock.fileno()
                p = subprocess.Popen(
                    [sys.executable, "-B", "-c", code],
                    pass_fds=[fd],
                    env=dict(os.environ, **env, **extra, SOCKET=str(fd)),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                sock.close()

                def stop():
                    if p.poll() is None:
                        p.terminate()
                        try:
                            p.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            p.kill()
                            p.wait(timeout=3)

                stack.callback(stop)
                return p

            stack.callback(sock.close)
            return port, launch

        api_port, launch_api = spawn(API, MINUTES_RECORDERS="4")
        base = f"http://127.0.0.1:{api_port}"
        agents = [
            spawn(
                AGENT,
                MINUTES_SLOT=str(i),
                AGENT_DATA_DIR=str(tmp_path / str(i)),
                MINUTES_API_URL=base,
            )
            for i in range(1, 5)
        ]
        procs = [launch_api(PORTS=",".join(str(p) for p, _ in agents))] + [
            launch() for _, launch in agents
        ]
        client = stack.enter_context(httpx.Client(base_url=base, trust_env=False, timeout=12))
        for port in [api_port] + [port for port, _ in agents]:
            until = time.monotonic() + 15
            while time.monotonic() < until:
                assert all(p.poll() is None for p in procs)
                try:
                    if client.get(f"http://127.0.0.1:{port}/healthz").status_code == 200:
                        break
                except httpx.RequestError:
                    pass
                time.sleep(0.1)
            else:
                raise AssertionError("startup_timeout")
        path = "/api/telemost/sessions"
        commands = [
            {
                "url": f"https://telemost.yandex.ru/j/fixture_{i}",
                "command_key": str(uuid4()),
                "recording_authorized": True,
                "analysis_types": ["tldr"],
            }
            for i in range(5)
        ]

        def states(expected):
            until = time.monotonic() + 15
            while time.monotonic() < until:
                listing = client.get(path).raise_for_status().json()
                if len(listing) == len(active) and all(s["status"] == expected for s in listing):
                    return
                time.sleep(0.1)
            raise AssertionError("state_timeout")

        with ThreadPoolExecutor(4) as threads:
            results = list(
                threads.map(lambda b: client.post(path, json=b).status_code, commands[:4])
            )
            assert results == [202] * 4
            active = commands[:4]
            states("recording")
            assert client.post(path, json=commands[4]).status_code == 409
            assert client.post(path, json=commands[0]).json()["id"] == commands[0]["command_key"]
            if interrupt:
                # Abruptly lose only this test subprocess, leaving its durable state.
                with Session() as s:
                    lost = (
                        s.scalars(select(RecorderRoute).where(RecorderRoute.slot == 2))
                        .one()
                        .session_id
                    )
                procs[2].kill()
                procs[2].wait(timeout=5)
                active = [b for b in active if b["command_key"] != lost]
                states("recording")
                assert client.get(path + "/" + lost).status_code == 503
                assert client.post(path, json=commands[4]).status_code == 409
                assert (tmp_path / "2" / lost / "state.json").exists()
            stops = list(
                threads.map(
                    lambda b: client.post(path + "/" + b["command_key"] + "/stop").status_code,
                    active,
                )
            )
            assert len(active) == (3 if interrupt else 4)
            assert stops == [202] * len(active)
            states("uploaded")
        with Session() as s:
            routes = list(s.scalars(select(RecorderRoute)))
            assert len(routes) == 4 and {r.slot for r in routes} == {1, 2, 3, 4}
            assert {r.slot for r in routes if r.active} == ({2} if interrupt else set())
            receipts = list(s.scalars(select(RecordingImport)))
            assert len(receipts) == len(active) == len({r.recording_sha256 for r in receipts})
            for row in routes:
                receipt = s.get(RecordingImport, row.session_id)
                if row.active:
                    assert receipt is None
                    continue
                assert receipt.complete
                m = s.get(Meeting, receipt.meeting_id)
                assert m.status == "queued"
                marker = tmp_path / str(row.slot) / row.session_id / "marker.wav"
                assert hashlib.sha256(marker.read_bytes()).hexdigest() == receipt.recording_sha256
                assert (DATA_DIR / "recordings" / m.recording).read_bytes() == marker.read_bytes()
