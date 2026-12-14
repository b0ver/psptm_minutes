"""Loopback-only test server with a fresh disposable database."""

import os
from pathlib import Path

import uvicorn

from app import api, db, recorder_pool

if (
    os.environ["DB_HOST"] != "127.0.0.1"
    or os.environ["DB_PASSWORD_FILE"] != "/run/test-db"
    or os.environ["TELEGRAM_ENABLED"] != "0"
    or set(os.listdir("/sys/class/net")) != {"lo"}
    or Path("/run/test-db").read_text().strip() != "test-only"
):
    raise SystemExit("not_isolated")
db.init()
recorder_pool.url = lambda n: f"http://127.0.0.1:{8090 + n}"
uvicorn.run(api.app, host="127.0.0.1", port=8080, log_level="critical", access_log=False)
