"""Exercise the recorder unmodified except for routing browser requests to local HTML."""

import os
import sys

import uvicorn

sys.path.insert(0, "/agent")
import service
from watchdog_run_probe import HTML

slot = int(os.environ["MINUTES_SLOT"])
if (
    slot not in range(1, 5)
    or set(os.listdir("/sys/class/net")) != {"lo"}
    or service.API != "http://127.0.0.1:8080"
):
    raise SystemExit("not_isolated")
launch = service.launch_session


async def fixture(browser, folder):
    context = await launch(browser, folder)
    html = HTML.replace("frequency.value=440", f"frequency.value={slot * 300}").replace(
        '<input type="text">',
        '<input type="text"><button aria-label="Включить камеру">Камера выключена</button>',
    )

    async def route(req):
        body = (
            html
            if "/private-join/" in req.request.url
            else '<iframe src="/private-join/fixture"></iframe>'
        )
        await req.fulfill(status=200, content_type="text/html; charset=utf-8", body=body)

    await context.route("**/*", route)
    await context.add_init_script("window.__agentCheckpointTimeslice=1000")
    return context


service.launch_session = fixture
uvicorn.run(service.app, host="127.0.0.1", port=8090 + slot, log_level="critical", access_log=False)
