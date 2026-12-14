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


def test_concurrent_recorders(tmp_path):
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
                if len(listing) == 4 and all(s["status"] == expected for s in listing):
                    return
                time.sleep(0.1)
            raise AssertionError("state_timeout")

        with ThreadPoolExecutor(4) as threads:
            results = list(
                threads.map(lambda b: client.post(path, json=b).status_code, commands[:4])
            )
            assert results == [202] * 4
            states("recording")
            assert client.post(path, json=commands[4]).status_code == 409
            assert client.post(path, json=commands[0]).json()["id"] == commands[0]["command_key"]
            stops = list(
                threads.map(
                    lambda b: client.post(path + "/" + b["command_key"] + "/stop").status_code,
                    commands[:4],
                )
            )
            assert stops == [202] * 4
            states("uploaded")
        with Session() as s:
            routes = list(s.scalars(select(RecorderRoute)))
            assert len(routes) == 4 and {r.slot for r in routes} == {1, 2, 3, 4}
            assert not any(r.active for r in routes)
            receipts = list(s.scalars(select(RecordingImport)))
            assert len(receipts) == 4 and len({r.recording_sha256 for r in receipts}) == 4
            for row in routes:
                receipt = s.get(RecordingImport, row.session_id)
                assert receipt.complete
                m = s.get(Meeting, receipt.meeting_id)
                assert m.status == "queued"
                marker = tmp_path / str(row.slot) / row.session_id / "marker.wav"
                assert hashlib.sha256(marker.read_bytes()).hexdigest() == receipt.recording_sha256
                assert (DATA_DIR / "recordings" / m.recording).read_bytes() == marker.read_bytes()
