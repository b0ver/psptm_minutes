"""Offline-only fixture server. Never install this runner in a release image."""
import asyncio
import hashlib
import sys
import time
from pathlib import Path

sys.path.insert(0,'/agent')
import httpx
import uvicorn
import service
from playwright.async_api import Download
from known_empty import KnownEmpty
from watchdog_run_probe import HTML, check_audio

RATE=5
MODES={'complete','return','unknown','outage','partial','lost_ack','disabled'}
launch_original=service.launch_session
post_original=httpx.AsyncClient.post
lost=set()
closed=set()
save_original=Download.save_as


class FixtureClock(KnownEmpty):
    def observe(self,sample,at):
        return super().observe(sample,at*RATE)


async def launch(chromium,folder):
    mode=service.sessions[Path(folder).name]['url'].rsplit('/',1)[-1].removeprefix('fixture_')
    if mode not in MODES:raise ValueError('fixture_mode_required')
    context=await launch_original(chromium,folder)
    context.on('close',lambda:closed.add(Path(folder).name))
    body=HTML.replace('aria-label="Участники">Участники 2','id="participants" aria-label="Участники">Участники 2')
    if mode=='partial':
        body=body.replace('if(!window.__probeSkipLaterDownloads || window.starts===1)a.click();','/* fixture: native export unavailable */')
    async def route(request):
        # Every browser request is fulfilled locally; Compose also has no egress.
        document=body if '/private-join/' in request.request.url else '<iframe src="/private-join/fixture"></iframe>'
        await request.fulfill(status=200,content_type='text/html; charset=utf-8',body=document)
    await context.route('**/*',route)
    await context.add_init_script(f'''(() => {{
      Object.defineProperty(navigator,'onLine',{{value:true,configurable:true}});
      const real=performance.now.bind(performance);
      performance.now=()=>real()*{RATE};
      window.__agentCheckpointTimeslice=250;
      let started=null;
      setInterval(()=>{{
        if(!window.starts)return;
        if(started===null)started=Date.now();
        const elapsed=Date.now()-started;
        const count=document.querySelector('#participants'),leave=document.querySelector('#leave');
        if(count)count.textContent=elapsed<2000?'Участники 2':'Участники 1';
        if(count && elapsed>=2000 && {mode!r}==='return')count.textContent=elapsed>=8000 && elapsed<9000?'Участники 2':'Участники 1';
        if(count && {mode!r}==='unknown')count.textContent=elapsed>=8000 && elapsed<9000?'Участники …':'Участники 1';
        if(leave && {mode!r}==='outage' && elapsed>=8000)leave.hidden=true;
        window.__agentSampleOccupancy?.();
      }},50);
    }})();''')
    return context


async def lost_ack(client,url,*args,**kwargs):
    response=await post_original(client,url,*args,**kwargs)
    sid=(kwargs.get('data') or {}).get('import_session')
    if sid and service.sessions[sid]['url'].endswith('/fixture_lost_ack') and sid not in lost:
        lost.add(sid)
        raise httpx.ReadError('synthetic accepted response lost')
    return response


async def mute(*args,**kwargs):
    pass  # No real devices exist. Device controls already have a separate probe.


async def slow_final_export(download,path):
    if any(s.get('status')=='finishing' and s['url'].endswith('/fixture_complete') for s in service.sessions.values()):
        await asyncio.sleep(1)  # Expose a deterministic repeated-finish race.
    return await save_original(download,path)


@service.app.get('/fixture/evidence/{sid}')
async def evidence(sid):
    state=service.sessions[sid]
    file=service.DATA/sid/state['recording_file']
    audio=await asyncio.to_thread(check_audio,file,1)
    return {**audio,'sha256':hashlib.sha256(file.read_bytes()).hexdigest(),
            'bytes':file.stat().st_size,'checkpoint_parts':len(list((service.DATA/sid/'checkpoints').glob('*.part'))),
            'browser_closed':sid in closed,'task_finished':sid not in service.tasks,'lost_ack_injected':sid in lost}


service.KnownEmpty=FixtureClock
service.launch_session=launch
service.mute_devices=mute
service.RECORDING_POLL_SECONDS=.1
service.NATIVE_DOWNLOAD_TIMEOUT_SECONDS=3
httpx.AsyncClient.post=lost_ack
Download.save_as=slow_final_export
uvicorn.run(service.app,host='0.0.0.0',port=8090,access_log=False,log_level='warning')
