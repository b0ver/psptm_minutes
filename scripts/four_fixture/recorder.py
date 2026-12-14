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

    if service.known_empty_enabled():
        # Docker has no external interfaces. Model connectivity in the DOM only.
        await context.add_init_script(
            "Object.defineProperty(navigator,'onLine',{value:true,configurable:true})"
        )
        # Slot 1 empties, 2 has a brief return, 3 never admits anyone else,
        # 4 loses its count. No accelerated clocks.
        html = html.replace(
            'aria-label="Участники">Участники 2',
            'id="count" aria-label="Участники">Участники ' + ("1" if slot == 3 else "2"),
        )
        html = html.replace(
            "window.starts=0;",
            f"""
        window.starts=0;
        const testSlot={slot};
        let sinceStart;
        setInterval(()=>{{
          if(!window.starts)return;
          sinceStart ??= performance.now();
          const age=performance.now()-sinceStart;
          const count=document.querySelector('#count');
          if(age<12000 || testSlot===3)return;
          const next=testSlot===4?'…':testSlot===2 && age>85000 && age<97000?'2':'1';
          if(count.textContent!=='Участники '+next)count.textContent='Участники '+next;
        }},100);
        """,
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
