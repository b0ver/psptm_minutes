"""Private ASGI wiring only. Exercise the real Minutes and recorder handlers on fixtures."""
import asyncio
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select

from app import api
from app.db import Meeting, RecordingImport, Session
from integrations.telemost import service


@pytest.fixture
def routes(client, monkeypatch, tmp_path):
    # The client fixture enters the API lifespan (temporary uploads and recordings).
    monkeypatch.setattr(service, 'DATA', tmp_path)
    monkeypatch.setattr(service, 'API', 'http://api:8080')
    for field in ('sessions', 'stops', 'tasks'):
        monkeypatch.setattr(service, field, {})
    calls, probe = [], {}

    async def record(request):
        calls.append((request.method, request.url.path))

    class LocalClient(httpx.AsyncClient):
        def __init__(self, **kwargs):
            destination = kwargs.get('base_url')
            assert destination in (None, 'http://api:8080', 'http://telemost-agent:8090')
            app = service.app if destination == 'http://telemost-agent:8090' else api.app
            super().__init__(transport=httpx.ASGITransport(app=app),
                             event_hooks={'request': [record]}, **kwargs)

        async def get(self, url, **kwargs):
            if '/api/recording-imports/' in url and 'receipt' in probe:
                return probe['receipt']()
            return await super().get(url, **kwargs)

    monkeypatch.setattr(httpx, 'AsyncClient', LocalClient)
    return calls, probe


def partial(**changes):
    sid = str(uuid4())
    folder = service.DATA / sid
    folder.mkdir()
    (folder / 'recovered.webm').write_bytes(b'synthetic fragment')
    service.sessions[sid] = {'id': sid, 'title': 'Synthetic', 'status': 'partial_saved',
                             'recording_complete': False, 'analysis_types': ['tldr'],
                             'recording_file': 'recovered.webm', **changes}
    return sid


@pytest.mark.parametrize('phase', ['starting', 'opening', 'preparing', 'waiting_host', 'joined',
                                   'recording', 'stopping', 'uploading', 'partial_saved'])
def test_cancel_entry_cannot_stop_a_joined_guest(routes, phase):
    calls, _ = routes
    sid = str(uuid4())

    async def run():
        service.sessions[sid] = {'id': sid, 'status': phase}
        task = service.tasks[sid] = asyncio.create_task(asyncio.sleep(60))
        signal = service.stops[sid] = asyncio.Event()
        async with httpx.AsyncClient(base_url=service.API) as client:
            response = await client.post(f'/api/telemost/sessions/{sid}/cancel-entry')
            if phase in {'starting', 'opening', 'preparing', 'waiting_host'}:
                assert response.status_code == 202
                assert response.json()['status'] == 'cancelled' and signal.is_set()
                assert response.json()['id'] == sid
                await asyncio.gather(task, return_exceptions=True)
                assert task.cancelled() and sid not in service.tasks
                assert (await client.post(f'/api/telemost/sessions/{sid}/cancel-entry')).status_code == 409
            else:
                assert response.status_code == 409
                assert service.sessions[sid]['status'] == phase
                assert not task.cancelling() and not signal.is_set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert all(not path.endswith('/stop') for _, path in calls)


def test_partial_double_click_is_one_request_and_one_incomplete_receipt(routes, client):
    calls, _ = routes
    sid = partial()
    path = f'/api/telemost/sessions/{sid}/accept-partial'

    async def run():
        async with httpx.AsyncClient(base_url=service.API) as local:
            responses = await asyncio.gather(local.post(path), local.post(path))
            assert sorted(r.status_code for r in responses) == [202, 409]
            accepted = next(r.json() for r in responses if r.status_code == 202)
            assert accepted['id'] == sid and accepted['status'] == 'uploading'
            assert accepted['recording_complete'] is False
            if sid in service.tasks:
                await asyncio.wait_for(service.tasks[sid], timeout=10)

    asyncio.run(run())
    assert service.sessions[sid]['status'] == 'uploaded'
    assert calls.count(('POST', '/api/meetings')) == 1
    assert all(not path.endswith('/import') for _, path in calls)
    with Session() as s:
        assert s.get(RecordingImport, sid).complete is False
        assert s.scalar(select(func.count()).select_from(Meeting)) == 1
    assert (service.DATA / sid / 'recovered.webm').read_bytes() == b'synthetic fragment'
    calls.clear()
    assert client.post(path).status_code == 409
    assert not calls  # Existing receipt is rejected locally, before contacting the agent.


@pytest.mark.parametrize('changes', [
    {'status': 'upload_uncertain'}, {'status': 'uploading'}, {'status': 'failed'},
    {'status': 'recording'}, {'recording_complete': True}, {'recording_complete': None},
    {'meeting_id': 'prior'}, {'recording_file': '../fixture'}, {'recording_file': 'missing.webm'},
    {'recovery_pending': True},
])
def test_partial_requires_a_recovered_unsubmitted_fragment(routes, client, changes):
    calls, _ = routes
    sid = partial(**changes)
    assert client.post(f'/api/telemost/sessions/{sid}/accept-partial').status_code == 409
    assert calls == [('POST', f'/sessions/{sid}/accept-partial')]
    assert not service.tasks


def test_partial_with_prior_attempt_is_not_replayed(routes, client):
    calls, _ = routes
    sid = partial()
    (service.DATA / sid / 'import-manifest.json').write_text('{}')
    assert client.post(f'/api/telemost/sessions/{sid}/accept-partial').status_code == 409
    assert calls == [('POST', f'/sessions/{sid}/accept-partial')]
    assert not service.tasks


def test_unexpected_partial_failure_preserves_fragment_and_blocks_reacceptance(routes, monkeypatch):
    sid = partial()
    attempts = []

    async def lost_response(session_id, file, complete):
        attempts.append((session_id, complete))
        raise OSError('synthetic failure')

    monkeypatch.setattr(service, 'import_recording', lost_response)

    async def run():
        path = f'/api/telemost/sessions/{sid}/accept-partial'
        async with httpx.AsyncClient(base_url=service.API) as local:
            assert (await local.post(path)).status_code == 202
            if sid in service.tasks:
                await service.tasks[sid]
            assert service.sessions[sid]['status'] == 'upload_uncertain'
            assert (await local.post(path)).status_code == 409

    asyncio.run(run())
    assert attempts == [(sid, False)]
    assert (service.DATA / sid / 'recovered.webm').is_file()


@pytest.mark.parametrize('mode,expected', [('changed', 409), ('found', 409), ('old-api', 503), ('down', 503)])
def test_receipt_check_cannot_authorize_another_phase_or_unknown_result(routes, client, mode, expected):
    calls, probe = routes
    sid = partial()

    def lookup():
        if mode == 'changed':
            service.sessions[sid]['status'] = 'upload_uncertain'
            return httpx.Response(404, json={'detail': 'Импорт пока не найден'})
        if mode == 'found':
            return httpx.Response(200, json={'id': 'existing'})
        if mode == 'old-api':
            return httpx.Response(404, json={'detail': 'Not Found'})
        raise httpx.ReadTimeout('synthetic timeout')

    probe['receipt'] = lookup
    assert client.post(f'/api/telemost/sessions/{sid}/accept-partial').status_code == expected
    assert calls == [('POST', f'/sessions/{sid}/accept-partial')]
    assert not service.tasks


@pytest.mark.parametrize('action', ['cancel-entry', 'accept-partial'])
def test_missing_or_mismatched_agent_never_falls_back_to_unconditional_action(client, monkeypatch, action):
    sid = str(uuid4())
    calls = []

    async def legacy(method, path):
        calls.append((method, path))
        if len(calls) == 1:
            return httpx.Response(404, json={'detail': 'Not Found'})
        return httpx.Response(202, json={'id': 'different', 'status': 'cancelled'})

    monkeypatch.setattr(api, 'telemost_request', legacy)
    path = f'/api/telemost/sessions/{sid}/{action}'
    assert client.post(path.replace(sid, 'invalid')).status_code == 422
    assert client.post(path, headers={'Origin': 'https://other.invalid'}).status_code == 403
    assert client.post(path).status_code == 404
    assert client.post(path).status_code == 502
    assert calls == [('POST', f'/sessions/{sid}/{action}')] * 2
