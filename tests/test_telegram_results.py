"""Private live result journey. Only the transport and finished speech/AI output are fixtures."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select, func
from app import telegram_ui as ui, telegram_results as results
from app.db import (Session, Meeting, Action, MeetingReport, RecordingImport, RecapImport,
                    TelegramResource, TelegramUser, TelegramCommand, TelegramEvent,
                    TelegramDialog, TelegramCard, now)
from app.telegram import dispatch_interface, DeliveryError
from app.telegram_reports import brief, report_names, suggestions


class Bot:
    def __init__(self):
        self.sent = []
        self.failure = None

    def call(self, method, payload):
        if self.failure:
            raise self.failure
        self.sent.append((method, payload))
        return {'message_id': 123}

    def deliver(self):
        while dispatch_interface(self, {'101', '202'}):
            pass


def enter(n, data=None, uid=101, chat=None, text='/start'):
    message = {'message_id': 12, 'from': {'id': uid}, 'text': text,
               'chat': {'id': chat or uid, 'type': 'private'}}
    update = {'update_id': n, 'message': message}
    if data:
        update = {'update_id': n, 'callback_query': {'message': message, 'from': {'id': uid},
                                                     'id': str(n), 'data': data}}
    with Session.begin() as s:
        return ui.handle(s, update, False, {'101','202'})


def button(number, prefix):
    with Session() as s:
        e = s.scalar(select(TelegramEvent).where(TelegramEvent.event_key == f'update:{number}'))
        return next(key['callback_data'] for row in e.payload['reply_markup']['inline_keyboard']
                    for key in row if key['callback_data'].startswith(prefix))


def start():
    enter(1, text='https://telemost.yandex.ru/j/synthetic_101')
    action = button(1, 'v2:launch:')
    assert 'устарела' in enter(2, action.replace('v2:', 'v1:'))[1]
    enter(3, action)
    assert 'устарела' in enter(4, action)[1]
    with Session.begin() as s:
        command = s.scalars(select(TelegramCommand)).one()
        assert command.body['analysis_types'] == ['tldr']
        assert command.body['recording_authorized']
        command.status = 'done'
        sid = command.id
    Bot().deliver()
    return sid


def meeting(s, user='101', sid=None, ready=True, bind=True):
    if not s.get(TelegramUser, user):
        s.add(TelegramUser(user_id=user, chat_id=user))
        s.flush()
    m = Meeting(title='Планерка', recording='fixture.wav', status='ready',
                transcript=[{'start': 0, 'end': 1, 'text': 'SYNTHETIC_SOURCE'}])
    s.add(m)
    s.flush()
    s.add(MeetingReport(meeting_id=m.id, template_id='tldr',
                        status='ready' if ready else 'queued', content='SYNTHETIC_BRIEF' if ready else None))
    if bind:
        s.add(TelegramResource(kind='meeting', resource_id=m.id, user_id=user))
    if sid:
        s.add(RecordingImport(session_id=sid, meeting_id=m.id, complete=False,
                              request_sha256='1'*64, recording_sha256='0'*64))
        s.get(TelegramCard, sid).snapshot = {'id': sid, 'status': 'uploaded', 'meeting_id': m.id}
    s.flush()
    return m.id


def ids(markup):
    data = [x['callback_data'] for row in markup['inline_keyboard'] for x in row]
    assert all(len(val.encode()) <= 64 for val in data)
    return [val.split(':')[-1] for val in data if val.startswith('v2:ask:')]


def test_short_draft_then_suggestions_including_after_429_and_restart():
    sid = start()
    with Session.begin() as s:
        mid = meeting(s, sid=sid, ready=False, bind=False)
    bot = Bot()
    ui.watch_cards(None)
    bot.deliver()
    assert not bot.sent
    for index,key in enumerate([f'v1:types:{mid}', f'v2:options:{mid}', f'v2:ask:{mid}:action_items'], 101):
        assert 'устарела' in enter(index, key)[1]
    with Session.begin() as s:
        row = s.scalar(select(MeetingReport))
        row.status, row.content = 'ready', 'SYNTHETIC_BRIEF'
    ui.watch_cards(None)
    bot.failure = DeliveryError('rate_limited', 30)
    assert dispatch_interface(bot)
    assert 'устарела' in enter(110, f'v2:ask:{mid}:action_items')[1]
    assert 'устарела' in enter(111, f'v2:brief:{mid}')[1]
    ui.watch_cards(None)
    assert not dispatch_interface(bot)
    with Session.begin() as s:
        event = s.scalars(select(TelegramEvent).where(TelegramEvent.status=='pending')).one()
        assert event.method == 'brief'
        event.next_attempt = now() - timedelta(seconds=1)
    bot = Bot()
    bot.deliver()
    ui.watch_cards(None)
    bot.deliver()
    assert [method for method, _ in bot.sent] == ['sendMessage', 'sendMessage']
    first, second = [payload for _, payload in bot.sent]
    assert first['chat_id'] == second['chat_id'] == '101'
    assert first['text'].startswith('Краткий итог · Черновик') and 'Неполная запись' in first['text']
    assert 'SYNTHETIC_BRIEF' in first['text'] and 'reply_markup' not in first
    assert 'SYNTHETIC_SOURCE' not in str(bot.sent)
    assert len(ids(second['reply_markup'])) == 6 and mid in str(second)
    with Session() as s:
        assert results.choices_open(s,'101',mid)
        assert s.scalar(select(func.count()).select_from(MeetingReport)) == 1
    with Session() as s:
        assert 'SYNTHETIC_' not in json.dumps(list(s.scalars(select(TelegramEvent.payload))))
        assert s.get(TelegramCard, sid).settled
    enter(5, f'v1:session:{sid}')
    ui.watch_cards(None)
    bot.deliver()
    assert sum('SYNTHETIC_BRIEF' in str(p) for _, p in bot.sent) == 1


@pytest.mark.parametrize('bad', ['owner', 'inactive', 'other_chat', 'recap', 'allowlist', 'session', 'receipt'])
def test_dispatch_rechecks_result_recipient_and_receipt(bad):
    sid = start()
    with Session.begin() as s:
        mid = meeting(s, sid=sid)
        s.add(TelegramUser(user_id='202', chat_id='202'))
    ui.watch_cards(None)
    with Session.begin() as s:
        if bad == 'owner':
            s.get(TelegramResource, ('meeting', mid)).user_id = '202'
        if bad == 'session':
            s.get(TelegramResource, ('session', sid)).user_id = '202'
        if bad == 'inactive':
            s.get(TelegramUser,'101').active = False
        if bad == 'other_chat':
            s.get(TelegramUser,'101').chat_id = '202'
        if bad == 'receipt':
            s.delete(s.get(RecordingImport, sid))
        if bad == 'recap':
            s.add(RecapImport(session_id=sid, meeting_id=mid, owner='101'))
    bot = Bot()
    assert dispatch_interface(bot, {'202'} if bad == 'allowlist' else {'101'})
    assert not dispatch_interface(bot) and not bot.sent


def test_foreign_snapshot_cannot_create_a_new_binding():
    sid = start()
    with Session.begin() as s:
        mid = meeting(s, bind=False)
        s.get(TelegramCard, sid).snapshot = {'id': sid, 'status': 'uploaded', 'meeting_id': mid}
    ui.watch_cards(None)
    bot = Bot()
    bot.deliver()
    assert 'SYNTHETIC' not in str(bot.sent) and mid not in str(bot.sent)
    with Session() as s:
        assert not s.get(TelegramResource, ('meeting',mid))


def test_choices_are_explicit_persistent_per_user_and_per_meeting():
    with Session.begin() as s:
        mid, new, other = meeting(s), meeting(s), meeting(s, '202')
        seen = []
        for page in range(3):
            seen.extend(ids(results.options(s,'101',mid,page)[1]))
        assert seen == list(report_names())
    assert 'устарела' in enter(1, f'v2:ask:{mid}:retro', 202)[1]
    assert 'устарела' in enter(2, f'v2:brief:{mid}', 202)[1]
    assert 'устарела' in enter(3, f'v2:ask:{mid}:tldr')[1]
    assert 'устарела' in enter(4, f'v2:ask:{mid}:unknown')[1]
    assert 'личный' in enter(5, f'v2:ask:{mid}:retro', chat=202)[1]
    for i, template in enumerate(['standup','retro','retro','hr_interview','customer_interview']):
        enter(10+i, f'v2:ask:{mid}:{template}')
        with Session() as s:
            assert len(ids(results.options(s,'101',new)[1])) == [6,5,5,5,4][i]
    enter(20, f'v2:ask:{new}:retro')
    with Session() as s:
        top = ids(results.options(s,'101',new)[1])
        assert top[0] == 'retro' and set(top) == {'standup','retro','hr_interview','customer_interview'}
        assert ids(results.options(s,'202',other)[1]) == suggestions({})
        assert not s.scalar(select(Action)) and not s.scalar(select(TelegramCommand))
        assert s.scalar(select(func.count()).select_from(MeetingReport)) == 8
    bot = Bot()
    bot.deliver()
    with Session.begin() as s:
        r = s.scalar(select(MeetingReport).where(MeetingReport.meeting_id==mid, MeetingReport.template_id=='retro'))
        r.status, r.content = 'ready', 'SYNTHETIC_REPORT'
        results.promote_files(s)
        results.promote_files(s)
    bot.deliver()
    docs = [p for method,p in bot.sent if method == 'sendDocument']
    assert len(docs) == 1 and docs[0]['chat_id'] == '101'
    assert b'SYNTHETIC_REPORT' in docs[0]['_document'][1]
    assert b'SYNTHETIC_SOURCE' not in docs[0]['_document'][1]


def test_clicks_do_not_approve_draft_or_restart_failed_report():
    with Session.begin() as s:
        mid = meeting(s)
        a = Action(meeting_id=mid, text='SYNTHETIC_DRAFT', source_seconds=0, evidence='fixture')
        s.add(a)
        s.flush()
    for i, op in enumerate(['d','p']):
        assert 'устарела' in enter(i, f'{op}:{a.id}:1')[1]
    enter(3, f'v2:ask:{mid}:action_items')
    with Session.begin() as s:
        report = s.scalar(select(MeetingReport).where(MeetingReport.template_id=='action_items'))
        report.status = 'failed'
        results.promote_files(s)
    enter(4, f'v2:ask:{mid}:action_items')
    with Session() as s:
        assert s.get(Action, a.id).status == 'draft'
        assert s.get(MeetingReport, report.id).status == 'failed'


@pytest.mark.parametrize('expired', [False, True])
def test_old_confirmation_and_changed_phase_are_safe(expired):
    sid = start()
    with Session.begin() as s:
        s.get(TelegramCard, sid).snapshot = {'id': sid, 'status':'waiting_host'}
    for n, op in enumerate(['retry','retry_yes','stop_yes','launch'], 5):
        assert 'устарела' in enter(n, f'v1:{op}:{sid}')[1]
    enter(10, f'v1:stop:{sid}')
    confirm = button(10,'v2:confirm:')
    with Session.begin() as s:
        if expired:
            s.get(TelegramDialog,'101').expires_at = now() - timedelta(seconds=1)
        else:
            s.get(TelegramCard,sid).snapshot = {'id':sid, 'status':'recording'}
    assert 'устарела' in enter(11, confirm)[1]
    assert not ui.command_one(None)


def test_partial_double_confirm_lost_ack_and_old_import_never_replay():
    sid = start()
    with Session.begin() as s:
        s.get(TelegramCard,sid).snapshot = {'id':sid, 'status':'partial_saved', 'recording_complete':False}
    enter(10, f'v2:partial:{sid}')
    confirm = button(10, 'v2:confirm:')
    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(lambda n: enter(n, confirm)[1], [11,12]))
    assert sum('устарела' in a for a in answers) == 1
    calls = []
    def lost(request):
        calls.append(request.url.path)
        raise httpx.ReadTimeout('synthetic')
    with httpx.Client(transport=httpx.MockTransport(lost)) as transport:
        assert ui.command_one(transport)
        assert not ui.command_one(transport)
    assert calls == [f'/api/telemost/sessions/{sid}/accept-partial']
    with Session.begin() as s:
        for i, kind in enumerate(['import','obsolete'],13):
            s.add(TelegramCommand(update_id=i,user_id='101',kind=kind,body={'session_id':sid}))
    assert ui.command_one(None) and ui.command_one(None)
    assert not ui.command_one(None)


def test_plain_brief_bounds_and_ranking_without_other_signals():
    assert len(brief('длинный текст ' * 500, partial=True)) < 900
    assert suggestions({'tldr':100,'unknown':100}) == suggestions({})
    assert suggestions({'retro':11, 'standup':8, 'lecture_notes':3, 'protocol':2, 'action_items':1}) == [
        'retro','standup','lecture_notes','protocol']
    with pytest.raises(ValueError):
        brief('  ')


def test_posted_card_gets_one_final_edit_even_after_rate_limit():
    sid = start()
    with Session.begin() as s:
        meeting(s, sid=sid)
        card = s.get(TelegramCard, sid)
        card.message_id = 567
        card.fingerprint = "stale"
    ui.watch_cards(None)
    bot = Bot()
    bot.failure = DeliveryError("rate_limited", 30)
    assert dispatch_interface(bot)
    bot.failure = None
    bot.deliver()
    with Session.begin() as s:
        event = s.scalars(select(TelegramEvent).where(
            TelegramEvent.card_id == sid, TelegramEvent.status == "pending")).one()
        event.next_attempt = now() - timedelta(seconds=1)
    bot.deliver()
    ui.watch_cards(None)
    bot.deliver()
    edits = [p for method, p in bot.sent if method == "editMessageText"]
    assert len(edits) == 1 and edits[0]["message_id"] == 567
    assert "Транскрипт готов" in edits[0]["text"] and "готово 1 из 1" in edits[0]["text"]
    assert sum("SYNTHETIC_BRIEF" in str(p) for _, p in bot.sent) == 1
