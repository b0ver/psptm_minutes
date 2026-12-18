"""Relay one hash-pinned synthetic №47 result into the offline staging worker."""

import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

REQUEST = "7af8b6a65c009ed275af025b0ba846d685f208d83a8c84c9c2db7e85a9b839b2"
RESULT = "b0229e14537abcf4265c665f138700b0350c43a115202583b3f3f1727c4cc437"


def require(ok):
    if not ok:
        raise SystemExit("stage_binding_refused")


def read(path, digest=None):
    data = path.read_bytes()
    require(digest is None or hashlib.sha256(data).hexdigest() == digest)
    return json.loads(data)


def export(root):
    pin = read(root / "pin.json", "e0bd6ba9b8887f263b13e23649bd906ae20ba3489ab7fad09672451e1676d839")
    receipt = read(root / "receipt.json", "5e2f22ac5153cba710a168e1ce9ce4ba39b0693de41f18d8dc61cbffc8ef8f70")
    require(receipt["count"] == pin["count"] == 1 and not receipt["training_allowed"])
    expected = read(root / "expected.json", pin["binding"])
    model = read(Path("app/draft47/model.json"))
    require(pin["prompt"] == model["prompt_sha256"])
    require(expected["image"] == model["lab_image_id"])
    require(set(expected["weights"]) == set(model["sha256"]))
    require(read(root / "queue.json")["state"] == "verified")
    phases = {}
    for spec in root.glob("run-*/spec.json"):
        folder = spec.parent
        status = read(folder / "status.json")
        phase = read(spec)["phase"]
        require(phase not in phases and phase == status["mode"] and status["status"] == "verified")
        require(read(folder / "binding.json") == expected)
        if phase == "batch":
            require(status["samples"] == 1 and status["failed"] == 0)
            require(status["digest"] == expected["files"]["eval-only.json"])
        phases[phase] = folder
    require(set(phases) == {"cancel", "batch"})
    data = (phases["batch"] / "synthetic.json").read_bytes()
    require(hashlib.sha256(data).hexdigest() == RESULT)
    require(not sys.stdout.isatty())
    sys.stdout.buffer.write(data)


def deliver():
    from app import draft47

    require(draft47.enabled() and os.getenv("TELEGRAM_ENABLED") == "0")
    require(os.getenv("DB_HOST") == "127.0.0.1")
    raw = sys.stdin.buffer.read(2_000_001)
    require(hashlib.sha256(raw).hexdigest() == RESULT)
    record = json.loads(raw)
    require(record["request_sha256"] == REQUEST)
    for _ in range(180):
        requests = list(draft47.SPOOL.glob("*.request"))
        if requests:
            break
        time.sleep(0.5)
    require(len(requests) == 1)
    pending = requests[0]
    require(re.fullmatch("[0-9a-f]{32}", pending.stem))
    require(hashlib.sha256(pending.read_bytes()).hexdigest() == REQUEST)
    record.update(tag=pending.stem, status="verified", profile=draft47.PROFILE,
                  weights=draft47.MODEL["sha256"], image=draft47.MODEL["lab_image_id"])
    tmp = pending.with_suffix(".sending")
    with tmp.open("x") as out:
        json.dump(record, out)
    try:
        os.link(tmp, pending.with_suffix(".reply"))
    finally:
        tmp.unlink()
    print("stage47_bound")


if __name__ == "__main__":
    if sys.argv[1:] == ["deliver"]:
        deliver()
    elif len(sys.argv) == 3 and sys.argv[1] == "export":
        export(Path(sys.argv[2]))
    else:
        raise SystemExit(2)
