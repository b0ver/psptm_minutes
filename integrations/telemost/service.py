"""Visible guest recorder. Native Telemost recording only; no cloud AI."""
import asyncio
import hashlib
import json
import os
import re
import shutil
import time
try:
    from .stale_capture_watchdog import StaleCaptureWatchdog
    from .known_empty import KnownEmpty, Departure
except ImportError:
    from stale_capture_watchdog import StaleCaptureWatchdog
    from known_empty import KnownEmpty, Departure
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4, UUID

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator

try:
    from .recording_controls import start_native_recording, stop_native_recording
    from .browser_session import launch_session, remove_browser_data
    from .devices import mute_devices
    from .checkpoints import Checkpoints, CheckpointError, atomic
    from .states import Status, TERMINAL, CONTROLS
    from .rollover import ROTATE_AFTER_SECONDS, ROTATION_TIMEOUT_SECONDS, rotate, prepare_stop
except ImportError:
    from recording_controls import start_native_recording, stop_native_recording
    from browser_session import launch_session, remove_browser_data
    from devices import mute_devices
    from checkpoints import Checkpoints, CheckpointError, atomic
    from states import Status, TERMINAL, CONTROLS
    from rollover import ROTATE_AFTER_SECONDS, ROTATION_TIMEOUT_SECONDS, rotate, prepare_stop

DATA = Path(os.environ.get('AGENT_DATA_DIR', '/data/telemost'))
API = os.environ.get('MINUTES_API_URL', 'http://api:8080')
NATIVE_DOWNLOAD_TIMEOUT_SECONDS = 90
UI_PROBE_TIMEOUT_SECONDS = 120
RECORDING_POLL_SECONDS = 3
sessions, stops, tasks = {}, {}, {}
capture_watchdogs = {}
recovery_gate = None
recovery_gate_loop = None


def valid_link(value):
    u = urlsplit(value.strip())
    if u.scheme != 'https' or u.netloc not in {'telemost.yandex.ru', 'telemost.yandex.com'} or not re.fullmatch(r'/j/[A-Za-z0-9_-]{8,128}', u.path) or u.query or u.fragment:
        raise ValueError('Нужна прямая HTTPS-ссылка https://telemost.yandex.ru/j/…')
    return u.geturl()


class Start(BaseModel):
    command_key: str | None = Field(default=None, max_length=36)
    url: str = Field(max_length=400)

    @field_validator('command_key')
    @classmethod
    def command(cls, value):
        return str(UUID(value)) if value is not None else None
    title: str = Field(default='Тест Телемоста', min_length=1, max_length=200)
    title_from_telemost: bool = True
    duration_minutes: int = Field(default=15, ge=1, le=120)
    admission_deadline: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    recording_deadline: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    recording_authorized: bool = False
    analysis_types: list[str] = Field(default_factory=lambda: ['tldr', 'meeting_notes', 'action_items', 'key_meanings', 'chapters'])

    @field_validator('url')
    @classmethod
    def link(cls, value):
        return valid_link(value)


class AgentError(Exception):
    pass


def persist(sid, **updates):
    if 'status' in updates:
        updates['status'] = Status(updates['status']).value
    sessions[sid].update(updates, updated_at=time.time())
    folder = DATA / sid
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic(folder / 'state.json', json.dumps(sessions[sid], ensure_ascii=False).encode())
    event = {k: sessions[sid].get(k) for k in ('status', 'error_code', 'end_reason')}
    log = folder / 'events.jsonl'
    if event != sessions[sid].get('_last_event'):
        sessions[sid]['_last_event'] = event
        with log.open('a') as out:
            out.write(json.dumps({'at': time.time(), **event}) + '\n')
            out.flush()
            os.fsync(out.fileno())



def public(sid):
    s = sessions[sid]
    return {k: s.get(k) for k in ['id', 'title','title_source','camera_off', 'status', 'error_code', 'created_at', 'updated_at', 'recording_started_at', 'duration_minutes', 'meeting_id', 'bytes', 'has_preview', 'end_reason', 'recording_complete', 'chunks', 'checkpoint_bytes', 'last_checkpoint_at', 'capture_health', 'recovered_audio_seconds', 'retryable', 'native_rotations', 'capture_discontinuities', 'recording_issue', 'chat_control_available', 'native_export_warning', 'native_files_expected', 'native_files_saved', 'rotation_error_code', 'rotation_elapsed_seconds', 'recovery_pending', 'recovery_event', 'import_http_status', 'auto_leave_enabled','occupancy','seen_other','alone_seconds','auto_leave_due']}


@asynccontextmanager
async def lifespan(app):
    DATA.mkdir(parents=True, exist_ok=True)
    seed = Path('/agent/nssdb')
    if seed.is_dir():
        shutil.copytree(seed, Path.home() / '.pki/nssdb', dirs_exist_ok=True)
    app.state.inventory_readable = True
    for path in DATA.glob('*/state.json'):
        try:
            state = json.loads(path.read_text())
            sid = str(__import__('uuid').UUID(state['id']))
            if path.is_symlink() or path.parent.is_symlink() or path.parent.name!=sid:
                raise ValueError('invalid_session_directory')
            Status(state['status'])
            sessions[sid] = state
            if state['status'] not in TERMINAL:
                persist(sid, recovery_pending=True)
                tasks[sid] = asyncio.create_task(startup_recovery(sid))
        except (ValueError, KeyError, OSError, TypeError, AttributeError):
            app.state.inventory_readable = False
            continue
    yield
    # Give the browser a chance to finish its native download on orderly shutdown.
    for stop in stops.values():
        stop.set()
    if tasks:
        await asyncio.wait(list(tasks.values()), timeout=45)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get('/healthz')
def health():
    return {'status': 'ok'}


@app.get('/capacity')
async def capacity():
    idle = (getattr(app.state, 'inventory_readable', False) and not tasks
            and all(s['status'] in TERMINAL and not s.get('recovery_pending')
                    for s in sessions.values()))
    return {'slot': int(os.environ.get('MINUTES_SLOT', '1')), 'idle': idle}


@app.get('/sessions')
def listing():
    return [public(sid) for sid in sorted(sessions, key=lambda x: sessions[x]['created_at'], reverse=True)][:30]


@app.get('/sessions/{sid}')
def session_status(sid: str):
    if sid not in sessions:
        raise HTTPException(404, 'Сессия не найдена')
    return public(sid)


@app.post('/sessions', status_code=202)
async def start(body: Start):
    if not body.recording_authorized:
        raise HTTPException(422, 'Подтвердите разрешение организатора и участников на запись')
    if body.command_key and body.command_key in sessions:
        prior = sessions[body.command_key].get('start_request',sessions[body.command_key])
        if any(prior.get(k) != v for k, v in body.model_dump().items()):
            raise HTTPException(409, 'Ключ запуска использован с другими параметрами')
        return public(body.command_key)
    if body.admission_deadline is not None and body.admission_deadline <= time.time():
        raise HTTPException(422, 'Время подключения истекло')
    if tasks or any(s['status'] not in TERMINAL for s in sessions.values()):
        raise HTTPException(409, 'Агент уже занят встречей. Сначала завершите её.')
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        try:
            available = (await client.get(API + '/api/analysis-types')).json()
        except Exception:
            raise HTTPException(503, 'Сервис протоколов недоступен') from None
    valid = {item['id'] for item in available}
    if not body.analysis_types or any(item not in valid for item in body.analysis_types):
        raise HTTPException(422, 'Выберите известные типы разборов')
    # Reconcile a concurrently accepted request before rechecking occupancy.
    if body.command_key and body.command_key in sessions:
        prior = sessions[body.command_key].get('start_request',sessions[body.command_key])
        if any(prior.get(k) != v for k, v in body.model_dump().items()):
            raise HTTPException(409, 'Ключ запуска использован с другими параметрами')
        return public(body.command_key)
    if tasks or any(s['status'] not in TERMINAL for s in sessions.values()):
        raise HTTPException(409, 'Агент уже занят встречей')
    if body.admission_deadline is not None and body.admission_deadline <= time.time():
        raise HTTPException(422, 'Время подключения истекло')
    sid = body.command_key or str(uuid4())
    sessions[sid] = {'id': sid, **body.model_dump(), 'start_request':body.model_dump(), 'created_at': time.time()}
    persist(sid, status='starting', error_code=None, bytes=0, has_preview=False, recording_complete=True, capture_health='not_started')
    stops[sid] = asyncio.Event()
    tasks[sid] = asyncio.create_task(run(sid))
    return public(sid)


@app.post('/sessions/{sid}/stop', status_code=202)
async def stop(sid: str):
    if sid not in sessions:
        raise HTTPException(404, 'Сессия не найдена')
    if sid in stops and sessions[sid]['status'] not in TERMINAL and sessions[sid]['status'] != 'uploading':
        stops[sid].set()
        if sessions[sid]['status'] in {'starting', 'opening', 'preparing', 'waiting_host'}:
            persist(sid, status='cancelled', error_code='cancelled_before_recording')
            tasks[sid].cancel()
        else:
            persist(sid, status='stopping')
    return public(sid)


@app.post('/sessions/{sid}/cancel-entry', status_code=202)
async def cancel_entry(sid: UUID):
    """Only abort admission. An already joined guest must never be stopped here."""
    sid = str(sid)
    state = sessions.get(sid)
    if not state:
        raise HTTPException(404, 'session_not_found')
    task, signal = tasks.get(sid), stops.get(sid)
    if (state.get('id') != sid or state.get('status') not in {'starting', 'opening', 'preparing', 'waiting_host'}
            or state.get('recording_started_at') is not None or state.get('recovery_pending')
            or state.get('meeting_id') or not task or task.done() or not signal or signal.is_set()):
        raise HTTPException(409, 'entry_no_longer_pending')
    # No await between checking the phase and cancelling the exact task. It may
    # not have reached its own finally block if cancelled during its first tick.
    def cleanup(finished):
        if tasks.get(sid) is finished:
            tasks.pop(sid, None)
            stops.pop(sid, None)
    task.add_done_callback(cleanup)
    signal.set()
    task.cancel()
    persist(sid, status='cancelled', error_code='cancelled_before_recording')
    return public(sid)


def _unsubmitted_partial(sid):
    state = sessions.get(sid)
    if not state:
        raise HTTPException(404, 'session_not_found')
    name = state.get('recording_file')
    if (state.get('id') != sid or state.get('status') != 'partial_saved'
            or state.get('recording_complete') is not False or state.get('meeting_id')
            or state.get('recovery_pending') or state.get('repair_requested') or sid in tasks
            or not isinstance(name, str) or not name or Path(name).name != name):
        raise HTTPException(409, 'partial_unavailable')
    file = DATA / sid / name
    if (file.parent.is_symlink() or file.is_symlink() or not file.is_file() or file.stat().st_size == 0
            or (file.parent / 'import-manifest.json').exists()):
        raise HTTPException(409, 'partial_unavailable')
    return file


@app.post('/sessions/{sid}/accept-partial', status_code=202)
async def accept_partial(sid: UUID):
    """Accept only a first import of a recovered fragment, never retry a prior import."""
    sid = str(sid)
    file = _unsubmitted_partial(sid)
    try:
        async with httpx.AsyncClient(timeout=5, trust_env=False, follow_redirects=False) as client:
            receipt = await client.get(API + '/api/recording-imports/' + sid)
        if receipt.status_code == 200:
            raise HTTPException(409, 'recording_already_imported')
        # A missing route on a mismatched API is not proof of an absent receipt.
        if receipt.status_code != 404 or receipt.json() != {'detail': 'Импорт пока не найден'}:
            raise HTTPException(503, 'receipt_unavailable')
    except (httpx.RequestError, ValueError):
        raise HTTPException(503, 'receipt_unavailable') from None

    async def work():
        try:
            # The existing importer rechecks the receipt and always uses this same key.
            await import_recording(sid, file, complete=False)
        except Exception:
            # Keep the fragment and prevent another acceptance after an uncertain send.
            persist(sid, status='upload_uncertain', error_code='upload_result_unknown', retryable=False)
        finally:
            tasks.pop(sid, None)

    # Revalidate after the last network await. The phase check and task claim
    # are synchronous on this agent's event loop, even for simultaneous clicks.
    if _unsubmitted_partial(sid) != file:
        raise HTTPException(409, 'partial_changed')
    persist(sid, status='uploading', error_code=None)
    tasks[sid] = asyncio.create_task(work())
    return public(sid)


@app.post('/sessions/{sid}/import', status_code=202)
async def retry_import(sid: str):
    if sid not in sessions:
        raise HTTPException(404, 'Сессия не найдена')
    if sid in tasks:
        raise HTTPException(409, 'Импорт уже выполняется')
    if sessions[sid]['status'] not in {'partial_saved', 'upload_uncertain'} and not (sessions[sid]['status']=='failed' and sessions[sid].get('error_code')=='recording_import_rejected'):
        raise HTTPException(409, 'Нет сохранённой записи для импорта')
    file = DATA / sid / sessions[sid].get('recording_file', 'recording.webm')
    if not file.is_file():
        raise HTTPException(409, 'Файл записи недоступен')
    async def work():
        try:
            await import_recording(sid, file, sessions[sid].get('recording_complete', True))
        finally:
            tasks.pop(sid, None)
    persist(sid, status='uploading', error_code=None)
    tasks[sid] = asyncio.create_task(work())
    return public(sid)


def recover_partial(sid, reason):
    folder = DATA / sid
    if sessions[sid].get('status') in {'saved', 'uploading'} and (folder / sessions[sid].get('recording_file', 'recording.webm')).is_file():
        persist(sid, status='upload_uncertain', error_code='upload_result_unknown', retryable=True)
        return
    try:
        result = Checkpoints(folder).assemble(folder / 'recovered.webm')
        persist(sid, status='partial_saved', error_code=reason, end_reason=sessions[sid].get('end_reason') or reason,
                recording_complete=False, recording_file='recovered.webm', bytes=(folder / 'recovered.webm').stat().st_size,
                capture_health='recovered', retryable=False, **result)
    except Exception:
        persist(sid, status='failed', error_code=reason, retryable=reason in {'browser_crash', 'agent_interrupted', 'waiting_room_timeout'} or reason.startswith('ui_timeout_'))


async def startup_recovery(sid):
    try:
        await recover_partial_async(sid, 'agent_interrupted')
    finally:
        tasks.pop(sid, None)


def recovery_event(sid, reason):
    state = sessions[sid]
    event_id = hashlib.sha256(f"{sid}:{reason}:{state['status']}".encode()).hexdigest()
    persist(sid, recovery_event={
        'event_id': event_id, 'session_id': sid, 'status': state['status'],
        'reason': reason, 'delivery': 'pending_owner_binding',
    })


async def recover_partial_async(sid, reason):
    # CPU decoding and hash verification must not block the agent's API/event loop.
    # No importer, STT or Telegram call is allowed in this recovery path.
    folder = DATA / sid
    prior = sessions[sid].get('status')
    if prior in {'saved', 'uploading'} and (folder / sessions[sid].get('recording_file', 'recording.webm')).is_file():
        persist(sid, status='upload_uncertain', error_code='upload_result_unknown',
                retryable=True, recovery_pending=False, repair_requested=False)
        recovery_event(sid, reason)
        return
    persist(sid, status='finishing', recovery_pending=True, repair_requested=False, capture_health='recovering')
    def assemble():
        result = Checkpoints(folder).assemble(folder / 'recovered.webm')
        return result, (folder / 'recovered.webm').stat().st_size
    try:
        global recovery_gate, recovery_gate_loop
        loop = asyncio.get_running_loop()
        if recovery_gate_loop is not loop:
            recovery_gate, recovery_gate_loop = asyncio.Semaphore(1), loop
        async with recovery_gate:
            result, size = await asyncio.to_thread(assemble)
        persist(sid, status='partial_saved', error_code=reason,
                end_reason=sessions[sid].get('end_reason') or reason,
                recording_complete=False, recording_file='recovered.webm', bytes=size,
                capture_health='recovered', retryable=False, recovery_pending=False, **result)
    except asyncio.CancelledError:
        # Leave durable pending state. Next startup retries without importing.
        raise
    except Exception:
        persist(sid, status='failed', error_code=reason, recovery_pending=False,
                recording_complete=False, capture_health='recovery_failed', retryable=False)
    recovery_event(sid, reason)


@app.get('/sessions/{sid}/recovery')
def recovery_status(sid: str):
    if sid not in sessions:
        raise HTTPException(404, 'Сессия не найдена')
    state = sessions[sid]
    return {'session_id': sid, 'status': state['status'],
            'recovery_pending': bool(state.get('recovery_pending')),
            'event': state.get('recovery_event')}


async def cleanup_and_import(sid, file, complete, browser):
    # Closing our isolated browser disconnects only this guest. Do not click
    # departure controls: Telemost may replace them as the meeting ends.
    closed = False
    try:
        await browser.close()
        closed = True
    except Exception:
        persist(sid, cleanup_error_code='browser_close_after_save_failed')
    await import_recording(sid, file, complete=complete)
    if closed and complete and sessions[sid].get('status') == 'uploaded' and not sessions[sid].get('native_export_warning'):
        try:
            remove_browser_data(DATA / sid)
        except OSError:
            persist(sid, cleanup_error_code='browser_profile_cleanup_failed')


async def import_recording(sid, file, complete=True):
    state = sessions[sid]
    persist(sid, status='uploading', recording_complete=complete, recording_file=file.name)
    context=state.get('meeting_context') or {}
    fields=[state['title'].strip(), list(dict.fromkeys(state['analysis_types'])), '', '', complete]
    if context:fields.append(json.dumps(context,sort_keys=True,ensure_ascii=False))
    request_digest = hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode()).hexdigest()
    digest = hashlib.sha256()
    with file.open('rb') as source:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            digest.update(block)
    atomic(DATA / sid / 'import-manifest.json', json.dumps({
        'version':1,'recording_file':file.name,'recording_sha256':digest.hexdigest(),
        'bytes':file.stat().st_size,'recording_complete':complete,
        'request_sha256':request_digest,'import_session':sid,
        'native_files_expected':state.get('native_files_expected'),
        'native_files_saved':state.get('native_files_saved'),
    },sort_keys=True).encode())
    async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=10), trust_env=False, follow_redirects=False) as client:
        for attempt in range(3):
            try:
                receipt = await client.get(API + '/api/recording-imports/' + sid)
                if receipt.status_code == 200:
                    saved = receipt.json()
                    if saved['recording_sha256'] != digest.hexdigest() or saved['recording_complete'] != complete or saved['request_sha256'] != request_digest:
                        persist(sid, status='failed', error_code='import_key_conflict', retryable=False)
                        return
                    persist(sid, status='uploaded', meeting_id=saved['id'], error_code=None)
                    return
                if receipt.status_code != 404:
                    receipt.raise_for_status()
                with file.open('rb') as audio:
                    response = await client.post(API + '/api/meetings', data={
                        'title': state['title'], 'analysis_types': json.dumps(state['analysis_types']),
                        'import_session': sid, 'recording_complete': str(complete).lower(),
                        'telemost_context':json.dumps(context,ensure_ascii=False) if context else ''},
                        files={'recording': ('telemost.webm', audio, 'audio/webm')})
                response.raise_for_status()
                persist(sid, status='uploaded', meeting_id=response.json()['id'], error_code=None)
                return
            except httpx.HTTPStatusError as error:
                if error.response.status_code < 500 and error.response.status_code != 429:
                    persist(sid, status='failed', error_code='recording_import_rejected', retryable=True,
                            import_http_status=error.response.status_code)
                    return
            except (httpx.RequestError, ValueError, KeyError):
                pass
            if attempt < 2:
                await asyncio.sleep(attempt + 1)
    persist(sid, status='upload_uncertain', error_code='upload_result_unknown', retryable=True)


@app.get('/sessions/{sid}/preview')
def preview(sid: str):
    if sid not in sessions or not (DATA / sid / 'preview.png').is_file():
        raise HTTPException(404, 'Снимок пока недоступен')
    return FileResponse(DATA / sid / 'preview.png', headers={'Cache-Control': 'no-store'})


async def capture_preview(page, sid):
    try:
        await page.screenshot(path=str(DATA / sid / 'preview.png'))
        persist(sid, has_preview=True)
        controls = []
        for child in page.frames:
            controls.append({'private_join': '/private-join/' in child.url, 'controls': await child.locator('button, input, [role=button]').evaluate_all("items => items.map(x => ({tag:x.tagName, role:x.getAttribute('role'), aria:x.getAttribute('aria-label'), type:x.getAttribute('type'), text:(x.innerText||'').slice(0,120)}))")})
        (DATA / sid / 'controls.json').write_text(json.dumps(controls, ensure_ascii=False))
        persist(sid, has_preview=True)
    except Exception:
        pass


def known_empty_enabled():
    # Independently opt in only after live UI authority acceptance.
    return os.getenv('MINUTES_KNOWN_EMPTY_ENABLED', '0') == '1'


async def run(sid):
    from playwright.async_api import async_playwright, TimeoutError as PWTimeout
    state, stop = sessions[sid], stops[sid]
    browser, page, driver, promo_task = None, None, None, None
    phase = 'browser'
    capture_watchdog = StaleCaptureWatchdog(time.monotonic())
    departure = Departure(KnownEmpty(), known_empty_enabled())
    monitor = departure.enabled or os.getenv('MINUTES_OCCUPANCY_OBSERVE') == '1'
    capture_watchdogs[sid] = capture_watchdog
    try:
        driver = await async_playwright().start()
        p = driver
        context = await launch_session(p.chromium, DATA / sid)
        browser = context.browser
        await context.add_init_script("""(() => {
          window.__agentStreams = [];
          if (!navigator.mediaDevices) return;
          const original = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
          navigator.mediaDevices.getUserMedia = async c => {
            const stream = await original(c); stream.getTracks().forEach(t => {t.enabled=false}); window.__agentStreams.push(stream); return stream;
          };
        })();""")
        checkpoints = Checkpoints(DATA / sid)
        capture_frame = None
        async def checkpoint_binding(source, packet):
            nonlocal capture_frame
            summary = await asyncio.to_thread(checkpoints.accept, packet)
            capture_frame = source['frame']
            if not packet.get('final'):
                capture_watchdog.capture_seen(time.monotonic(), summary['chunks'])
            persist(sid, capture_health='healthy', **summary)
            return {'accepted': True}
        await context.expose_binding('agentCheckpoint', checkpoint_binding)
        async def lifecycle_binding(source, reason):
            if isinstance(reason, str) and reason in {'meeting_ended', 'removed', 'chat_stop'} and not sessions[sid].get('observed_end_reason'):
                persist(sid, observed_end_reason=reason)
        await context.expose_binding('agentLifecycle', lifecycle_binding)
        await context.add_init_script(path=str(Path(__file__).with_name('checkpoint.js')))
        await context.add_init_script(path=str(Path(__file__).with_name('meeting_observer.js')))
        await context.add_init_script(path=str(Path(__file__).with_name('lifecycle.js')))
        if monitor:
            await context.add_init_script(path=str(Path(__file__).with_name('known_empty.js')))
        # Only synthetic devices exist in the container; host devices are not mounted.
        await context.grant_permissions(['microphone', 'camera'])
        page = context.pages[0] if context.pages else await context.new_page()
        network_errors, browser_errors = [], []
        def failed_request(request):
            host = urlsplit(request.url).hostname
            code = re.search(r'net::[A-Z_]+', request.failure or '')
            if len(network_errors) < 30:
                network_errors.append({'host': host, 'code': code.group() if code else 'request_failed'})
        page.on('requestfailed', failed_request)
        page.on('pageerror', lambda error: browser_errors.append(type(error).__name__))
        console_codes = set()
        def classify_console_error(message):
            if message.type != 'error':
                return
            # Never persist console text: it can contain meeting content.
            known = {'QuotaExceededError': 'quota_exceeded', 'FILE_ERROR_NO_SPACE': 'no_space',
                     'Failed to write blobs': 'blob_write_failed',
                     'ERR_INSUFFICIENT_RESOURCES': 'insufficient_resources',
                     'OutOfMemoryError': 'out_of_memory'}
            found = {code for token, code in known.items() if token in message.text}
            if found - console_codes:
                console_codes.update(found)
                persist(sid, native_console_codes=sorted(console_codes))
        page.on('console', classify_console_error)

        async def dismiss_promos():
            next_preview = 0
            while True:
                try:
                    # An unrelated close button can stop recording or leave a
                    # call. Onboarding is the only dialog we dismiss, before
                    # recording starts. Recording controls have their own flow.
                    for scope in page.frames if sessions[sid]['status'] in {'preparing', 'waiting_host', 'joined'} else []:
                        for label in ('Закрыть ознакомление',):
                            close = scope.locator('button[aria-label="' + label + '"]')
                            if await close.is_visible() and await close.is_enabled():
                                await close.evaluate('(button) => button.click()')
                except Exception:
                    pass
                if time.monotonic() > next_preview and sessions[sid]['status'] in {'preparing', 'waiting_host'}:
                    await capture_preview(page, sid)
                    persist(sid, network_errors=network_errors, browser_errors=browser_errors[:30])
                    next_preview = time.monotonic() + 10
                await asyncio.sleep(0.5)
        promo_task = asyncio.create_task(dismiss_promos())

        # Keep native download alive and save it immediately; path never comes from remote filename.
        new_download = asyncio.Event()
        download_errors = []
        native_saved = 0
        async def save(download, index):
            nonlocal native_saved
            try:
                name = 'recording.webm' if index == 0 else f'native-{index:03d}.webm'
                await download.save_as(str(DATA / sid / name))
                native_saved += 1
            except Exception:
                download_errors.append('recording_download_failed')
        download_tasks = []
        def on_download(download):
            download_tasks.append(asyncio.create_task(save(download, len(download_tasks))))
            new_download.set()
        page.on('download', on_download)
        phase = 'navigation'
        persist(sid, status='opening')
        await page.goto(state['url'], wait_until='domcontentloaded', timeout=60000)
        phase = 'guest'
        persist(sid, status='preparing')
        phase = 'guest'
        continue_button = page.locator('button').filter(has_text=re.compile(r'^Продолжить в браузере$'))
        frame = None
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if await continue_button.is_visible():
                await continue_button.evaluate('(button) => button.click()')
                await capture_preview(page, sid)
            frame = next((child for child in page.frames if '/private-join/' in child.url), None)
            if frame and await frame.locator('input[type=text]').is_visible():
                break
            await asyncio.sleep(0.5)
        else:
            raise AgentError('telemost_guest_frame_timeout')
        phase = 'guest_name'
        await frame.locator('input[type=text]').fill('Ассистент протокола · запись', timeout=15000)
        phase = 'guest_devices'
        await mute_devices([page,frame],require_camera=True)
        persist(sid,camera_off=True)
        if stop.is_set():
            raise AgentError('cancelled_before_join')
        phase = 'guest_join'
        await frame.locator('button').filter(has_text=re.compile(r'^Подключиться$')).evaluate('(button) => button.click()')
        persist(sid, status='waiting_host')
        await capture_preview(page, sid)
        leave = frame.get_by_role('button', name=CONTROLS['leave'], exact=True)
        phase = 'admission'
        admission_ms = 180000 if state.get('admission_deadline') is None else max(1, int((state['admission_deadline'] - time.time()) * 1000))
        await leave.wait_for(timeout=admission_ms)
        try:
            await mute_devices([frame],require_camera=False)
        except Exception:
            pass  # Synthetic tracks are already disabled by the init script.
        persist(sid, status='joined')
        # Meeting name is exposed by Telemost's call-information popup.
        share=frame.locator('[data-testid="share-button"]')
        try:
            if await share.count() and await share.first.is_visible():
                await share.first.evaluate('(button)=>button.click()')
                await frame.locator('[data-testid="formatted-call-info"]').wait_for(timeout=3000)
                await frame.evaluate('()=>window.__agentSampleMeeting?.()')
                await page.keyboard.press('Escape')
        except Exception:
            pass
        try:
            observed=await frame.evaluate('()=>window.__agentMeetingObserver || {}')
        except Exception:
            observed={}
        if state.get('title_from_telemost',True):
            room_title=observed.get('title')
            named=bool(room_title and room_title.strip() not in {'Яндекс Телемост','Звонок в Яндекс Телемосте'})
            if not named:
                room_title='Телемост · '+state['url'].rsplit('/',1)[-1]
            persist(sid,title=room_title[:200],title_source='telemost' if named else 'meeting_link')
        phase = 'record_start'
        if stop.is_set():
            persist(sid, status='cancelled', error_code='cancelled_before_recording')
            return
        # Keep the room open even when recorder controls fail after admission.
        try:
            chat = frame.get_by_role('button', name='Чат', exact=True).or_(
                frame.get_by_role('button', name='Чат встречи', exact=True)).first
            if await chat.is_visible():
                await chat.evaluate('(button) => button.click()')
        except Exception:
            pass
        for scope in page.frames:
            try:
                await scope.evaluate('() => window.__agentArmCommands?.()')
            except Exception:
                pass
        recording_issue = None
        try:
            if await start_native_recording(page, frame, should_stop=lambda: stop.is_set() or bool(state.get('observed_end_reason'))) is False:
                persist(sid, status='cancelled', error_code='cancelled_before_recording')
                return
        except Exception:
            recording_issue = 'recording_start_failed'
        started = time.time()
        origins=[]
        for scope in page.frames:
            try:
                origins.append(await scope.evaluate('()=>window.__agentRecordingStartedAt || null'))
            except Exception:
                pass
        native_start=next((value for value in origins if value),None)
        if native_start:
            for scope in page.frames:
                try:
                    await scope.evaluate('(at)=>{window.__agentRecordingStartedAt=at}',native_start)
                except Exception:
                    pass
        persist(sid, status='recording', recording_started_at=started)
        native_started, rotations, discontinuities = started, 0, 0
        rotation_attempted = False
        persist(sid, native_rotations=0, capture_discontinuities=0, **departure.snapshot(),
                recording_issue=recording_issue, recording_complete=not bool(recording_issue))
        await capture_preview(page, sid)
        phase = 'recording'
        capture_watchdog.reset(time.monotonic())
        end_reason = 'user_stop'
        rotation_failed = False
        while True:
            if state.get('observed_end_reason') in {'meeting_ended', 'removed', 'chat_stop'}:
                end_reason = state['observed_end_reason']
                break
            try:
                await asyncio.wait_for(stop.wait(), timeout=RECORDING_POLL_SECONDS)
                break
            except asyncio.TimeoutError:
                pass
            if state.get('repair_requested'):
                persist(sid, repair_requested=False)
                raise AgentError('owner_requested_recovery')
            if capture_watchdog.expired(time.monotonic()):
                raise AgentError('capture_ui_stalled')  # Recovery only, never automatic import.
            if not browser.is_connected() or page.is_closed():
                raise AgentError('browser_crash')  # The browser has actually gone away.
            try:
                async with asyncio.timeout(UI_PROBE_TIMEOUT_SECONDS):
                    lifecycle = [await scope.evaluate('() => {window.__agentArmCommands?.();return window.__agentSampleLifecycle?.() || {}}')
                                 for scope in page.frames]
                    reason = next((item.get('reason') for item in lifecycle
                                   if item.get('reason') in {'meeting_ended', 'removed', 'chat_stop'}), None)
                    if reason:
                        end_reason = reason
                        break
                    persist(sid, chat_control_available=any(item.get('chat_available') for item in lifecycle))
                    # A missing toolbar can be a reconnect or a new frame. It is not
                    # a reason to disconnect our guest or infer the end of a call.
                    if not await leave.is_visible():
                        departure.reset()
                        current = next((child for child in page.frames if '/private-join/' in child.url), None)
                        if current:
                            frame = current
                            leave = frame.get_by_role('button', name=CONTROLS['leave'], exact=True)
                        persist(sid, capture_health='ui_unavailable', **departure.snapshot())
                        continue
                    if monitor:
                        occupancy = await frame.evaluate('() => window.__agentArmOccupancy?.() || {}')
                        should_leave = departure.observe(occupancy, time.monotonic())
                        persist(sid, **departure.snapshot())
                        if should_leave and not stop.is_set() and not state.get('observed_end_reason'):
                            end_reason = 'known_empty_120s'
                            break
                    capture_watchdog.ui_seen(time.monotonic())
                    await mute_devices([frame], require_camera=False)
                    try:
                        observed = await frame.evaluate('()=>{window.__agentSampleMeeting?.();return window.__agentMeetingObserver || {}}')
                        paused = any([await scope.evaluate('()=>!!window.__agentRecordingHadPause') for scope in page.frames])
                        observed['timing_reliable'] = bool(native_start and not paused)
                        if not observed['timing_reliable']: observed['turns'] = []
                        if observed.get('source') == 'telemost_ui': persist(sid, meeting_context=observed)
                    except Exception:
                        pass
                    checkpoint = await (capture_frame or frame).evaluate('() => window.__agentCheckpoint || {state: "unsupported"}')
                    if checkpoint['state'] == 'final':
                        # Do not restart a participant's native stop, and do not
                        # leave the room. Wait for the owner's explicit exit rule.
                        recording_issue = recording_issue or 'native_recording_stopped'
                        diagnostic = await (capture_frame or frame).evaluate('() => window.__agentContinuousCapture?.nativeStopDiagnostic || {}')
                        safe_diagnostic = {
                            'trigger': diagnostic.get('trigger') if diagnostic.get('trigger') in {'native_event', 'agent_rotation', 'agent_stop', 'page_stop'} else 'unknown',
                            'error': diagnostic.get('error') if diagnostic.get('error') in {'none', 'other', 'UnknownError', 'InvalidModificationError', 'SecurityError', 'NotSupportedError', 'OutOfMemoryError'} else 'unknown',
                            'pagehide': diagnostic.get('pagehide') is True,
                        }
                        site = diagnostic.get('callsite')
                        if isinstance(site, dict) and re.fullmatch(r'[A-Za-z0-9._-]{1,120}\.js', str(site.get('script', ''))) and all(type(site.get(k)) is int and 0 < site[k] < 100_000_000 for k in ('line', 'column')):
                            safe_diagnostic['callsite'] = {k: site[k] for k in ('script', 'line', 'column')}
                        storage = [await scope.evaluate('() => ({errors: window.__agentContinuousCapture?.storageErrors || [], blob: window.__agentContinuousCapture?.blobWriteFailed === true})') for scope in page.frames]
                        safe_diagnostic['storage_errors'] = sorted({code for item in storage for code in item.get('errors', []) if code in {'QuotaExceededError', 'UnknownError', 'DataError', 'DataCloneError', 'AbortError', 'ConstraintError', 'InvalidStateError', 'TransactionInactiveError', 'NotFoundError', 'ReadOnlyError', 'other'}})
                        safe_diagnostic['blob_write_failed'] = any(item.get('blob') is True for item in storage)
                        persist(sid, capture_health='native_stopped', recording_issue=recording_issue,
                                recording_complete=False, native_stop_diagnostic=safe_diagnostic)
                        continue
                    last_ack = checkpoint.get('lastAck', started * 1000) / 1000
                    health = 'unavailable' if checkpoint['state'] in {'unsupported', 'idle'} else ('failed' if checkpoint['state'] == 'failed' else ('delayed' if time.time() - last_ack > 45 else 'healthy'))
                    persist(sid, capture_health='rotation_failed' if rotation_failed else health)
                    captures = [await scope.evaluate('() => window.__agentContinuousCapture || {}')
                                for scope in page.frames]
                    rotations = max(rotations, sum(c.get('rotations', 0) for c in captures))
                    if rotations != sessions[sid].get('native_rotations'):
                        persist(sid, native_rotations=rotations)
                    discontinuities = max(discontinuities, sum(c.get('discontinuities', 0) for c in captures))
                    if discontinuities != sessions[sid].get('capture_discontinuities'):
                        persist(sid, capture_discontinuities=discontinuities, recording_complete=False)
                    if not rotation_failed and time.time() - native_started >= ROTATE_AFTER_SECONDS:
                        rotation_attempted = True
                        persist(sid, capture_health='rotating')
                        rotation_started = time.monotonic()
                        try:
                            async def start_next_recording(page, frame):
                                return await start_native_recording(page, frame, should_stop=lambda: stop.is_set() or bool(state.get('observed_end_reason')), restart=True)
                            continued = await rotate(page, frame, leave, stop, float('inf'),
                                                     start_next_recording, stop_native_recording)
                        except Exception as error:
                            known = {'native_start_command_unavailable', 'native_recording_start_not_confirmed', 'native_recording_disabled', 'continuous_capture_unavailable'}
                            detail = str(error)
                            code = detail if detail in known else ('rotation_deadline_exceeded' if isinstance(error, asyncio.TimeoutError) else 'native_control_timeout' if isinstance(error, PWTimeout) else 'native_rotation_error')
                            persist(sid, rotation_error_code=code, rotation_elapsed_seconds=round(time.monotonic()-rotation_started, 3))
                            for scope in page.frames:
                                try:
                                    await scope.evaluate('() => window.__agentAbortRollover?.()')
                                except Exception:
                                    pass
                            recording_issue = 'native_rotation_failed'
                            rotation_failed = True
                            persist(sid, capture_health='rotation_failed', recording_issue=recording_issue,
                                    recording_complete=False)
                            continue
                        if continued:
                            rotations += 1
                            native_started = time.time()
                            persist(sid, native_rotations=rotations, capture_health='healthy')
            except Exception:
                # Temporary UI/metadata errors must not close a live browser.
                departure.reset()
                persist(sid, capture_health='ui_unavailable', **departure.snapshot())
        phase = 'finalization'
        try:
            observed=await frame.evaluate('()=>{window.__agentStopMeetingObserver?.();return window.__agentMeetingObserver || {}}')
            paused=any([await scope.evaluate('()=>!!window.__agentRecordingHadPause') for scope in page.frames])
            observed['timing_reliable']=bool(native_start and not paused)
            if not observed['timing_reliable']:observed['turns']=[]
            if observed.get('source')=='telemost_ui':persist(sid,meeting_context=observed)
        except Exception:pass
        persist(sid, status='finishing', end_reason=end_reason)
        try:
            await prepare_stop(page)
            await stop_native_recording(frame, leave, end_reason)
        except Exception:
            recording_issue = recording_issue or 'recording_stop_failed'
        try:
            capture_scope = capture_frame or frame
            await capture_scope.evaluate('() => window.__agentFinalizeCheckpoint?.()')
            final_deadline = time.monotonic() + 15
            while time.monotonic() < final_deadline:
                if await capture_scope.evaluate('() => ["final", "failed", "idle", "unsupported"].includes(window.__agentCheckpoint?.state)'):
                    break
                await asyncio.sleep(.1)
        except Exception:
            pass
        try:
            captures = [await scope.evaluate('() => window.__agentContinuousCapture || {}') for scope in page.frames]
            rotations = max(rotations, sum(c.get('rotations', 0) for c in captures))
            persist(sid, native_rotations=rotations)
        except Exception:
            pass
        file = DATA / sid / 'recording.webm'
        if rotations or (rotation_attempted and checkpoints.summary()['chunks']):
            file = DATA / sid / 'continuous.webm'
            try:
                result = await asyncio.to_thread(checkpoints.assemble, file)
            except CheckpointError:
                raise AgentError('continuous_recording_invalid') from None
            if not result['checkpoint_final']:
                raise AgentError('continuous_recording_not_final')
            captures = [await scope.evaluate('() => window.__agentContinuousCapture || {}')
                        for scope in page.frames]
            discontinuities = max(discontinuities, sum(c.get('discontinuities', 0) for c in captures))
            persist(sid, capture_discontinuities=discontinuities)
        async def wait_downloads():
            while len(download_tasks) < rotations + 1:
                await new_download.wait()
                new_download.clear()
            await asyncio.gather(*download_tasks)
        # A validated, final continuous audio file is canonical. Native
        # exports are additional files; retain their recovery profile on failure.
        mirror_ready = file.name == 'continuous.webm'
        try:
            await asyncio.wait_for(wait_downloads(), timeout=NATIVE_DOWNLOAD_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            if not mirror_ready:
                raise
            persist(sid, native_export_warning='native_download_timeout')
        if download_errors:
            if not mirror_ready:
                raise AgentError(download_errors[0])
            persist(sid, native_export_warning='native_download_failed')
        persist(sid, native_files_expected=rotations + 1, native_files_saved=native_saved)
        if not file.is_file() or not file.stat().st_size:
            raise AgentError('empty_recording_file')
        complete = not discontinuities and not recording_issue and end_reason != 'removed'
        persist(sid, status='saved', recording_file=file.name, recording_complete=complete, bytes=file.stat().st_size)
        await cleanup_and_import(sid, file, complete, browser)
        browser = None
    except AgentError as e:
        if str(e) == 'cancelled_before_join':
            persist(sid, status='cancelled', error_code=str(e), retryable=False)
        else:
            await recover_partial_async(sid, str(e))
    except httpx.RequestError:
        persist(sid, status='upload_uncertain', error_code='upload_result_unknown')
    except httpx.HTTPStatusError:
        persist(sid, status='failed', error_code='recording_import_rejected')
    except PWTimeout as error:
        flags = [label for label in ('intercepts pointer events', 'not enabled', 'not stable', 'outside of the viewport', 'detached', 'waiting for locator') if label in str(error)]
        persist(sid, diagnostic_flags=flags)
        reason = 'waiting_room_timeout' if phase == 'admission' else 'ui_timeout_' + phase
        await recover_partial_async(sid, reason)
    except asyncio.TimeoutError:
        await recover_partial_async(sid, 'recording_download_timeout')
    except Exception:
        await recover_partial_async(sid, 'browser_crash' if phase in {'recording', 'finalization'} else 'ui_failed_' + phase)
    finally:
        if promo_task:
            promo_task.cancel()
        if browser:
            if page:
                try:
                    await asyncio.wait_for(capture_preview(page, sid), timeout=10)
                except Exception:
                    pass
            try:
                await asyncio.wait_for(browser.close(), timeout=10)
            except Exception:
                pass
        if driver:
            try:
                await asyncio.wait_for(driver.stop(), timeout=10)
            except Exception:
                pass
        stops.pop(sid, None)
        tasks.pop(sid, None)
        capture_watchdogs.pop(sid, None)


try:
    from .recorder_control import install as install_control
except ImportError:
    from recorder_control import install as install_control
install_control(app, globals())


def recovery_events(after: str = '', limit: int = 50):
    limit = max(1, min(100, limit))
    ids = sorted(sid for sid, state in sessions.items() if sid > after and state.get('recovery_event'))
    page = ids[:limit]
    return {'items': [sessions[sid]['recovery_event'] for sid in page],
            'next_cursor': page[-1] if len(ids) > limit else None}
