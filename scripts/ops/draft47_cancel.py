"""Cancellation probe embedded only in a new, hash-bound job controller."""

import itertools


def cancel(cid, poll):
    import subprocess
    import threading
    import time

    from __main__ import cleanup, client, need, run, write

    proc = subprocess.Popen(
        client(cid, "cancel"),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    samples = []
    ready = threading.Event()

    def consume():
        for line in proc.stdout:
            value = int(line) if line.strip().isdigit() else -1
            samples.append((time.monotonic(), value))
            ready.set()

    reader = threading.Thread(target=consume, daemon=True)
    reader.start()
    start = time.monotonic()
    # Observe progress at the stream, not just at the slower DB polling cadence.
    ready.wait(0.35)
    while True:
        sm = poll()
        snap = samples.copy()
        alive = proc.poll() is None
        elapsed = time.monotonic() - start
        write(
            run / "cancel-observation.json",
            {"count": len(snap), "alive": alive, "sm": sm, "ms": round(elapsed * 1000)},
        )
        need(alive and all(v > 0 for _, v in snap) and elapsed < 420, "stream")
        if sm and len(snap) > 1 and snap[-1][0] - snap[0][0] >= 0.15:
            break
    low, high = snap[0][1], snap[-1][1]
    need(
        high > low > 0 and all(y[1] > x[1] for x, y in itertools.pairwise(snap)),
        "progress",
    )
    t = time.monotonic()
    cleanup()
    need(proc.wait(timeout=4) != 0, "cancel_failed")
    reader.join(timeout=1)
    need(not reader.is_alive() and all(v > 0 for _, v in samples), "cancel_failed")
    return {
        "stream_min": low,
        "stream_max": high,
        "stop_ms": round((time.monotonic() - t) * 1000),
        "sm_positive": True,
    }
