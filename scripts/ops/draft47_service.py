"""Host-side request consumer. Immutable worker identity and guard per deployment."""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path


def require(ok):
    if not ok:
        raise ValueError("invalid_binding")


def scoped_guard(template, cid, tag, digest, claim, production):
    """Keep all independent probes. Replace only the three queue counts on live jobs."""
    mid, attempt, pid, source = claim
    require(
        re.fullmatch("[a-f0-9-]{36}", mid) and type(attempt) is int and type(pid) is int
    )
    for token, size in [(source, 64), (cid, 64), (digest, 64), (tag, 32)]:
        require(re.fullmatch("[a-f0-9]{" + str(size) + "}", token))
    template = template.replace("ThreadPoolExecutor(8)", "ThreadPoolExecutor(11)")
    if production:
        lines = template.splitlines(keepends=True)
        # Original unscoped query still covers calendar, commands and recorder routes.
        for key in ("meetings where", "meeting_analysis a", "meeting_reports r"):
            (index,) = [
                i
                for i, line in enumerate(lines)
                if line.startswith(" +(select count(*) from " + key)
            ]
            del lines[index]
        template = "".join(lines)
    script = f"from app.draft47.claim import probe; print(int(not probe({tag!r},{digest!r},{claim!r})))"
    # The standard probe formats errors via names.index(), even on success.
    # The isolated worker ID is deliberately not a production service name.
    insert = (
        "  def scope_check():\n"
        f"   need(cmd('docker','exec',{cid!r},'python','-B','-c',{script!r})=='0','claim_lost')\n"
        "  jobs.append(pool.submit(scope_check))\n"
    )
    require(template.count("  jobs.append(pool.submit(ollama))") == 1)
    return template.replace(
        "  jobs.append(pool.submit(ollama))",
        insert + "  jobs.append(pool.submit(ollama))",
    )


def serve(binding, fingerprint, once):
    import draft47_broker as broker

    require(hashlib.sha256(binding.read_bytes()).hexdigest() == fingerprint)
    conf = json.loads(binding.read_bytes())
    cid = conf["worker"]
    require(re.fullmatch("[a-f0-9]{64}", cid))
    prod = conf["mode"] == "production"
    require(prod or conf["mode"] == "staging")
    if prod:
        require(
            os.getenv("INVOCATION_ID")
            and "minutes-draft47.service" in Path("/proc/self/cgroup").read_text()
        )
        require(conf["binding"][1].split()[1] == cid)
    fmt = '{{.Image}} {{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "com.docker.compose.service"}} {{.State.Running}}'
    require(
        broker.run("docker", "inspect", "-f", fmt, cid).decode().split()
        == [conf["gpu"], conf["project"], "worker", "true"]
    )
    require(
        conf["project"] == "psptm-minutes"
        if prod
        else re.fullmatch("stage47x[0-9]+", conf["project"])
    )
    if not prod:
        network = (
            broker.run("docker", "inspect", "-f", "{{.HostConfig.NetworkMode}}", cid)
            .decode()
            .strip()
        )
        require(
            network.startswith("container:")
            and broker.run(
                "docker",
                "inspect",
                "-f",
                "{{.HostConfig.NetworkMode}}",
                network.split(":")[1],
            ).strip()
            == b"none"
        )
    started = time.monotonic()
    while not once or time.monotonic() - started < 90:
        raw = broker.run(
            "docker", "exec", cid, "python", "-IB", "-c", broker.FETCH, conf["mode"]
        )
        if raw:
            token = raw.split(b" ", 1)[0].decode()
            require(re.fullmatch("[a-f0-9]{32}", token))
            if not (broker.LAB / ("live47-" + token)).exists():
                try:
                    broker.handle(cid, raw, conf)
                except (
                    ValueError,
                    OSError,
                    subprocess.SubprocessError,
                    KeyError,
                    TypeError,
                ):
                    print("draft47_refused", flush=True)
                    if once:
                        raise
                    # Explicit negative receipt. Never substitute a stale result.
                    msg = raw.split(b" ", 1)[1]
                    broker.run(
                        "docker",
                        "exec",
                        "-i",
                        cid,
                        "python",
                        "-IB",
                        "-c",
                        broker.PUT,
                        conf["mode"],
                        data=json.dumps(
                            {
                                "status": "deferred",
                                "tag": token,
                                "request_sha256": hashlib.sha256(msg).hexdigest(),
                            }
                        ).encode(),
                    )
                    time.sleep(30)
                if once:
                    return
        time.sleep(2)
    raise TimeoutError("no_request")


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    os.umask(0o077)
    try:
        serve(Path(sys.argv[1]), sys.argv[2], sys.argv[3:] == ["--once"])
    except Exception as exc:  # noqa: BLE001 - never log request data
        print("service_stopped", type(exc).__name__, flush=True)
        sys.exit(1)
