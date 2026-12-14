"""Private Recap Telegram transport with synthetic data, real registry and PostgreSQL."""
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.db import (Action, Meeting, MeetingReport, RecapImport, RecordingImport,
                    Session, TelegramResource)
from app.recap_bridge.core import Rejected
from app.recap_bridge.gateway import deliver_pending, handle, principal
from app.recap_bridge.http_port import MinutesPort, QueuedBridge
from app.recap_bridge.inbox import Inbox
from app.recap_ingress import app
from app.telegram_reports import report_names


class Journey:
    def __init__(self, path, client, patch):
        self.path, self.client, self.patch = path, client, patch
        self.sent, self.acks, self.posts = [], [], []
        self.downloads, self.lose = 0, False
        self.restart()

    def restart(self, owner='101'):
        self.owner = owner
        self.patch.setenv('RECAP_OWNER', owner)
        self.bridge = QueuedBridge(self.path, UUID(int=17), owner, 'tldr',
            lambda u: principal(u, owner), None, MinutesPort(self))

    def get(self, *args, **kwargs):
        return self.client.get(*args, **kwargs)

    def post(self, url, **kwargs):
        self.posts.append(url)
        result = self.client.post(url, **kwargs)
        if self.lose:
            self.lose = False
            raise httpx.ReadTimeout('synthetic')
        return result

    def bot(self, method, payload, document=None):
        if method == 'answerCallbackQuery':
            self.acks.append(payload)
            return
        assert payload['chat_id'] == self.owner
        self.sent.append((method, payload, document))

    def enter(self, text='/files', *, key=None, data=b'fixture', click=None,
              actor=None, chat=None, kind='private', is_bot=False):
        sender = {'id': int(actor or self.owner), 'is_bot': is_bot}
        msg = {'from': sender, 'chat': {'id': int(chat or self.owner), 'type': kind}, 'text': text}
        if key:
            msg['document'] = {'file_id': 'internal', 'file_unique_id': key,
                               'file_name': 'fixture-name.wav', 'file_size': len(data)}
        if click is not None:
            query = {'id': 'q', 'from': sender, 'message': msg, 'data': click}
            msg['from'] = {'id': 42, 'is_bot': True}
            update = {'callback_query': query}
        else:
            update = {'message': msg}

        def download(_):
            self.downloads += 1
            return data

        handle(update, self.owner, self.bridge, self.bot, download)

    def buttons(self, op, index=-1):
        keys = self.sent[index][1].get('reply_markup', {}).get('inline_keyboard', [])
        data = [key['callback_data'] for row in keys for key in row]
        assert all(len(item.encode()) <= 64 for item in data)
        return [item for item in data if item.startswith(f'rc2:{op}:')]

    def ready(self, key='one', section='tldr', status='ready'):
        with Session.begin() as s:
            mid = s.get(RecapImport, self.bridge._uuid(key)).meeting_id
            meeting = s.get(Meeting, mid)
            meeting.status, meeting.transcript = 'ready', [{'text': 'fixture'}]
            row = s.scalar(select(MeetingReport).where(
                MeetingReport.meeting_id == mid, MeetingReport.template_id == section))
            row.status, row.content = status, 'synthetic-result-' + section
            return mid

    def poll(self):
        deliver_pending(self.bridge, self.bot)


@pytest.fixture
def j(monkeypatch, tmp_path):
    key = tmp_path / 'fixture-key'
    key.write_text('x' * 40)
    monkeypatch.setenv('RECAP_BRIDGE_KEY_FILE', str(key))
    monkeypatch.setenv('RECAP_NAMESPACE', str(UUID(int=17)))
    path = tmp_path / 'registry'
    path.mkdir(mode=0o700)
    with TestClient(app, headers={'Authorization': 'Bearer ' + 'x'*40}) as client:
        yield Journey(path, client, monkeypatch)


def test_private_upload_duplicate_and_order_across_restart(j):
    j.enter()
    assert 'Мои загрузки' in j.sent[-1][1]['text']
    j.enter(key='one')
    card, = j.buttons('file')
    j.enter(key='one')
    j.enter(key='alias')
    assert all('уже принят' in msg[1]['text'] for msg in j.sent[-2:])
    assert j.buttons('file') == [card]
    assert len(j.posts) == 1
    j.enter(click=card)
    assert 'В очереди' in j.sent[-1][1]['text']
    j.sent.clear()
    j.poll()
    assert not j.sent
    j.ready()
    j.restart()
    j.poll()
    j.restart()
    j.poll()
    assert [m[0] for m in j.sent] == ['sendMessage', 'sendMessage']
    assert j.sent[0][1]['text'].startswith('Краткий итог · Черновик')
    assert 'reply_markup' not in j.sent[0][1]
    assert len(j.buttons('ask')) == 6
    j.enter(click=card)
    j.enter(click=j.buttons('open')[0])
    assert len(j.buttons('ask')) == 6
    assert j.downloads == 3 and j.posts == ['/submit/one']
    registry = j.bridge.db.read_bytes()
    for marker in (b'fixture', b'internal', b'synthetic-result'):
        assert marker not in registry


def test_reports_explicit_once_full_catalog_and_scoped_preference(j):
    j.enter(key='one')
    j.ready()
    j.poll()
    all_types = []
    for size in (6, 6, 3):
        j.enter(click=j.buttons('all')[-1])
        assert len(j.buttons('ask')) == size
        all_types.extend(j.buttons('ask'))
    assert len(all_types) == len(report_names())
    chosen = all_types[-3:] + [max(all_types, key=len)]
    for key in chosen:
        j.enter(click=key)
        j.enter(click=key)
    assert len(j.posts) == 5
    check, = j.buttons('get')
    template = chosen[-1].split(':')[-1]
    j.ready(section=template)
    j.enter(click=check)
    assert not any(m[0] == 'sendDocument' for m in j.sent)
    j.enter(click=j.buttons('doc')[0])
    assert j.sent[-1][0] == 'sendDocument' and j.sent[-1][2] == 'synthetic-result-' + template
    assert Inbox(j.bridge).reports() == {c.split(':')[-1]: 1 for c in chosen}
    j.restart()
    j.enter(key='two', data=b'fixture2')
    j.ready('two')
    j.poll()
    assert {x.split(':')[-1] for x in j.buttons('ask')} == {x.split(':')[-1] for x in chosen}
    j.restart(owner='202')
    j.enter()
    assert not j.buttons('file')
    assert Inbox(j.bridge).reports() == {}
    j.enter(click=chosen[-1])
    assert 'устарела' in j.acks[-1]['text']
    j.enter(key='one')
    j.ready()
    j.poll()
    assert len(j.buttons('ask')) == 6
    with Session() as s:
        for model in (Action, TelegramResource):
            assert not s.scalar(select(func.count()).select_from(model))
        assert s.scalar(select(func.count()).select_from(RecordingImport)) == 3


def test_untrusted_or_stale_controls_cannot_import_or_request(j):
    j.enter(key='one')
    j.ready()
    j.poll()
    key = j.buttons('ask')[0]
    j.sent.clear()
    for params in ({'actor': 202}, {'chat': 202}, {'kind': 'group'}, {'is_bot': True}):
        j.enter(click=key, **params)
        j.enter(key='other', **params)
    assert not j.sent and not j.acks
    for stale in ('v1:launch:x', 'rc2:retry:' + j.bridge._uuid('one'), 'rc2:list:-1',
                  'rc2:file:' + str(uuid4()), key + ':extra', 'rc2:file:../', 'x' * 100):
        j.enter(click=stale)
        assert 'устарела' in j.acks[-1]['text']
    assert not j.sent and j.downloads == 1 and j.posts == ['/submit/one']


def test_read_only_reconciliation_after_loss_without_media_replay(j):
    j.lose = True
    with pytest.raises(Rejected, match='submission_uncertain'):
        j.enter(key='one')
    j.restart()
    j.enter()
    j.enter(click=j.buttons('file')[0])
    j.ready()
    j.poll()
    assert len(j.buttons('ask')) == 6
    assert j.downloads == 1 and j.posts == ['/submit/one']


@pytest.mark.parametrize('which', (1, 2))
def test_lost_telegram_reply_never_automatically_repeats(j, which):
    j.enter(key='one')
    j.ready()
    j.sent.clear()

    def unreliable(*args):
        j.bot(*args)
        if len(j.sent) == which:
            raise httpx.ReadTimeout('synthetic')

    deliver_pending(j.bridge, unreliable)
    j.restart()
    j.poll()
    assert len(j.sent) == which
    j.enter('/result one')
    assert len(j.buttons('ask')) == 6
    assert j.posts == ['/submit/one']


def test_legacy_rows_only_open_on_explicit_request(j):
    j.bridge.submit({'message': {'from': {'id': 101}, 'chat': {'id': 101, 'type': 'private'}}},
                    'one', '.wav', b'fixture')
    j.ready()
    j.restart()
    j.poll()
    assert not j.sent
    j.enter()
    j.enter(click=j.buttons('file')[0])
    j.enter(click=j.buttons('open')[0])
    assert len(j.buttons('ask')) == 6
    j.poll()
    assert len(j.sent) == 4 and j.posts == ['/submit/one']


def test_ingress_rechecks_owner_type_and_never_requeues_failed_report(j):
    j.enter(key='one')
    sid = j.bridge._uuid('one')
    mid = Inbox(j.bridge).get(sid)['meeting_id']
    url = f'/reports/{mid}/protocol'
    assert j.client.post(url).status_code == 409
    j.ready()
    assert j.client.post(url, headers={'Authorization': ''}).status_code == 403
    assert j.client.post(f'/reports/{mid}/unknown').status_code == 422
    assert j.client.post(f'/reports/{mid}/tldr').status_code == 422
    assert j.client.post(url).json() == {'status': 'queued'}
    j.ready(section='protocol', status='failed')
    assert j.client.post(url).json() == {'status': 'failed'}
    assert j.client.get('/result/' + mid + '?report_type=protocol').json() == {'status': 'failed'}
    j.restart('202')
    assert j.client.post(url).status_code == 404
    assert j.client.get('/result/' + mid).status_code == 404
    assert j.client.get('/receipt/' + sid).status_code == 404


def test_receipt_timeout_never_unlocks_or_resubmits_then_manual_read_rearms(j):
    j.lose = True
    with pytest.raises(Rejected, match='submission_uncertain'):
        j.enter(key='one')
    with j.bridge._registry() as con:
        con.execute('UPDATE recap_ui_uploads SET created=unixepoch()-901')
    j.restart()
    j.poll()
    j.poll()
    assert len(j.sent) == 1
    assert 'вручную' in j.sent[0][1]['text']
    with pytest.raises(Rejected, match='in_flight'):
        j.enter(key='other', data=b'unrelated')
    j.enter(click=j.buttons('file')[0])
    j.ready()
    j.poll()
    assert len(j.buttons('ask')) == 6 and j.posts == ['/submit/one']


def test_legacy_digest_alias_is_owned_and_does_not_change_fingerprint(j):
    import hashlib
    j.bridge.submit({'message': {'from': {'id': 101}, 'chat': {'id': 101, 'type': 'private'}}},
                    'one', '.wav', b'fixture')
    with j.bridge._registry() as con:
        before = tuple(con.execute('SELECT * FROM uploads').fetchone())
    j.restart()
    j.enter(key='different-id')
    assert j.buttons('file') == ['rc2:file:' + j.bridge._uuid('one')]
    assert j.posts == ['/submit/one']
    with j.bridge._registry() as con:
        assert tuple(con.execute('SELECT * FROM uploads').fetchone()) == before
    j.restart('202')
    digest = hashlib.sha256(b'fixture').hexdigest()
    assert j.bridge.backend.duplicate(digest) is None
    assert j.client.get('/ready', headers={'X-Recap-Owner': '101'}).status_code == 403
    assert j.client.get('/ready', headers={'X-Recap-Namespace': str(uuid4())}).status_code == 403


def test_incompatible_registry_fails_closed_before_ui_writes(j):
    # Synthetic SQLite only. No alteration of a previous schema by the gateway.
    with j.bridge._registry() as con:
        con.execute('ALTER TABLE uploads RENAME COLUMN terminal TO legacy_marker')
    with pytest.raises(Rejected, match='unsupported_registry'):
        j.enter(key='one')
    with j.bridge._registry() as con:
        assert not con.execute("SELECT 1 FROM sqlite_master WHERE name='recap_ui_uploads'").fetchone()
    assert j.downloads == 0 and not j.posts


def test_owner_change_preserves_pending_delivery_and_failed_body_never_leaves(j):
    j.enter(key='one')
    j.ready(status='failed')
    j.sent.clear()
    j.restart('202')
    j.poll()
    assert not j.sent
    j.restart('101')
    j.poll()
    j.poll()
    assert len(j.sent) == 1 and 'Не удалось' in j.sent[0][1]['text']
    assert 'synthetic-result' not in j.sent[0][1]['text']
    assert not j.buttons('ask')
    j.enter(key='other', data=b'unrelated')
    assert len(j.posts) == 2
