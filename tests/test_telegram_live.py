"""Owner-scoped Telegram screens. All sessions, receipts and identities are synthetic."""
from datetime import timedelta
import json
from uuid import uuid4

import pytest
from sqlalchemy import select

from app import telegram_live as live, telegram_ui as ui
from app.db import (CalendarOccurrence, CalendarSubscription, Meeting, RecordingImport,
                    RecordingSupervision, Session, TelegramCard, TelegramCommand,
                    TelegramDialog, TelegramEvent, TelegramResource, TelegramUser, now)


@pytest.fixture
def db():
    with Session.begin() as s:
        for uid in ('101', '202', '303'):
            s.add(TelegramUser(user_id=uid, chat_id=uid))
        s.flush()
        yield s


def seed(s, status='recording', user='101', title='Синтетика', **extra):
    sid = str(uuid4())
    state = {'id': sid, 'title': title, 'status': status, 'created_at': now().timestamp() - 150,
             '_agent_confirmed_at': now().timestamp() - 1, 'capture_health': 'healthy', **extra}
    card = TelegramCard(session_id=sid, user_id=user, snapshot=state)
    s.add_all([card, TelegramResource(kind='session', resource_id=sid, user_id=user)])
    s.flush()
    return card


def click(s, data, user='101'):
    output = []
    assert live.live_callback(s, user, data.split(':'), lambda text, kb: output.append((text, kb)))
    assert len(output) == 1
    return output[0]


def data(view, prefix):
    return next(b['callback_data'] for row in view[1]['inline_keyboard']
                for b in row if b['callback_data'].startswith(prefix))


def test_start_home_and_connect_request_only_link(db):
    update = {'update_id': 1, 'message': {'from': {'id': 101}, 'chat': {'id': 101, 'type': 'private'},
                                        'text': '/start'}}
    ui.handle(db, update, False, {'101'})
    start = db.scalar(select(TelegramEvent)).payload
    assert 'СветЛановна' in start['text'] and '4 общих места' in start['text']
    assert 'не подтверждено' in start['text']
    connect = data((None, start['reply_markup']), 'v2:liveconnect')
    message = {'message_id': 42, 'chat': {'id': 101, 'type': 'private'}}
    update = {'update_id': 2, 'callback_query': {'id': 'q', 'from': {'id': 101},
                                                  'message': message, 'data': connect}}
    ui.handle(db, update, False, {'101'})
    assert db.get(TelegramDialog, '101').step == 'link'
    assert db.scalar(select(TelegramCommand)) is None


def test_private_list_prioritizes_active_and_paginates_completed(db):
    active = seed(db, 'waiting_host')
    foreign = seed(db, user='202', title='FOREIGN')
    for index in range(6):
        seed(db, 'uploaded', title=f'Завершена {index}')
    view = live.home(db, '101')
    assert 'занято 1 из 1' in view[0]
    assert data(view, 'v1:session:') == 'v1:session:' + active.session_id
    assert 'Ждет допуска' in str(view) and 'Завершенные · 6' in str(view)
    assert 'FOREIGN' not in str(view) and foreign.session_id not in str(view)
    first = click(db, data(view, 'v2:livedone:'))
    second = click(db, data(first, 'v2:livedone:1'))
    assert str(first).count('v1:session:') == 5 and str(second).count('v1:session:') == 1
    assert data(second, 'v2:livedone:0')
    detail = live.card_view(db, '101', active.snapshot)
    assert 'Отменить подключение' in str(detail) and 'Запись еще не началась' in detail[0]
    assert data(detail, 'v1:stop:') == 'v1:stop:' + active.session_id
    assert db.scalar(select(TelegramCommand)) is None


def test_calendar_label_does_not_grant_another_user_access(db, monkeypatch):
    card = seed(db, title='Синтетический календарь')
    sub = CalendarSubscription(username='synthetic', credential='fixture', calendar_href='/fixture',
                               title='Synthetic')
    db.add(sub)
    db.flush()
    db.add(CalendarOccurrence(subscription_id=sub.id, event_key='synthetic', title='Synthetic',
                              uid='fixture', recurrence_id='', starts_at=now(), session_id=card.session_id))
    for mapping in ({}, {sub.id: '202'}):
        monkeypatch.setenv('MINUTES_CALENDAR_RECOVERY_OWNERS_JSON', json.dumps(mapping))
        for uid in ('101', '202'):
            assert card.session_id not in str(live.home(db, uid))
            assert 'Синтетический календарь' not in str(live.home(db, uid))
    monkeypatch.setenv('MINUTES_CALENDAR_RECOVERY_OWNERS_JSON', json.dumps({sub.id: '101'}))
    assert 'Календарь' in live.home(db, '101')[0]
    assert 'Календарь' in live.card_view(db, '101', card.snapshot)[0]
    assert 'Календарь' not in str(live.home(db, '202'))
    with pytest.raises(ValueError):
        live.card_view(db, '202', card.snapshot)
    db.get(TelegramResource, ('session', card.session_id)).user_id = '202'
    for uid in ('101', '202'):
        assert card.session_id not in str(live.home(db, uid))
        with pytest.raises(ValueError):
            click(db, 'v2:liveverify:' + card.session_id, uid)


@pytest.mark.parametrize('status', ['recording', 'uploaded'])
def test_corrupt_snapshot_cannot_redirect_owner_or_leak_title_on_start(db, status):
    a = seed(db, status)
    b = seed(db, status, user='202', title='FOREIGN')
    a.snapshot = dict(b.snapshot)
    ui.handle(db, {'update_id': 3, 'message': {'from': {'id': 101}, 'chat': {'id': 101, 'type': 'private'},
                                             'text': '/start'}}, False, {'101'})
    payload = str(db.scalar(select(TelegramEvent)).payload)
    assert 'FOREIGN' not in payload and a.session_id not in payload and b.session_id not in payload
    assert 'Завершенные · 1' not in payload
    with pytest.raises(ValueError):
        click(db, 'v2:liveverify:' + a.session_id)
    with pytest.raises(ValueError):
        live.card_view(db, '101', a.snapshot)


@pytest.mark.parametrize('bad', [
    {'_agent_confirmed_at': None}, {'_agent_issue': 'unavailable'}, {'_stop_uncertain': True},
    {'_agent_confirmed_at': 1}, {'_agent_confirmed_at': 9000000000000},
])
def test_old_or_unconfirmed_observations_never_claim_current_occupancy(db, bad):
    card = seed(db, **bad)
    view = live.home(db, '101')
    assert 'Статус не подтвержден' in str(view) and 'занято 1 из 1' not in str(view)
    assert 'livewatch' not in str(click(db, 'v2:liveconnect'))
    assert 'Идет запись' not in str(view)
    assert 'Последнее известное состояние' in live.card_view(db, '101', card.snapshot)[0]


def test_ninety_minutes_is_a_reminder_only_for_authorized_operator(db, monkeypatch):
    monkeypatch.setenv('MINUTES_RECORDING_OPERATORS', '101,202')
    monkeypatch.setenv('MINUTES_RECORDING_EXTENSION_MINUTES', '90')
    start = now() - timedelta(minutes=95)
    card = seed(db, recording_started_at=start.timestamp())
    row = RecordingSupervision(session_id=card.session_id, started_at=start,
                               due_at=start + timedelta(minutes=90), observed_at=now(),
                               observed_status='recording', generation=2)
    db.add(row)
    view = live.card_view(db, '101', card.snapshot)
    assert 'двух часов' in view[0] and 'Напомнить через 90 мин' in str(view)
    assert data(view, 'v1:dur_extend:') == f'v1:dur_extend:{card.session_id}:2'
    row.due_at = now() + timedelta(minutes=85)
    view = live.card_view(db, '101', card.snapshot)
    assert 'Следующее напоминание' in view[0] and 'dur_extend' not in str(view)
    monkeypatch.delenv('MINUTES_RECORDING_OPERATORS')
    row.due_at = start + timedelta(minutes=90)
    assert 'dur_extend' not in str(live.card_view(db, '101', card.snapshot))
    assert db.scalar(select(TelegramCommand)) is None


def test_checkpoint_read_only_no_inferred_completeness(db):
    at = now() - timedelta(minutes=2)
    card = seed(db, capture_health='native_stopped', chunks=2, last_checkpoint_at=at.timestamp())
    view = live.card_view(db, '101', card.snapshot)
    assert 'звук' in view[0] and at.astimezone(live.MSK).strftime('%H:%M') in view[0]
    verify = data(view, 'v2:liveverify:')
    assert 'Полнота записи не подтверждена' in click(db, verify)[0]
    with pytest.raises(ValueError):
        click(db, verify, '202')
    card.snapshot = {**card.snapshot, 'chunks': 0}
    assert 'неизвестно' in click(db, verify)[0]
    assert db.scalar(select(TelegramCommand)) is None


@pytest.mark.parametrize('status', ['partial_saved', 'upload_uncertain'])
def test_import_check_is_a_private_receipt_lookup_never_a_retry(db, status):
    card = seed(db, status)
    view = live.card_view(db, '101', card.snapshot)
    assert 'v1:retry' not in str(view)
    check = data(view, 'v2:liveimport:')
    assert 'Подтверждения импорта пока нет' in click(db, check)[0]
    meeting = Meeting(title='Synthetic', recording='fixture.wav')
    db.add(meeting)
    db.flush()
    db.add(RecordingImport(session_id=card.session_id, meeting_id=meeting.id, complete=False,
                           recording_sha256='0'*64, request_sha256='1'*64))
    assert meeting.id not in str(click(db, check))
    db.add(TelegramResource(kind='meeting', resource_id=meeting.id, user_id='101'))
    result = click(db, check)
    assert 'Импорт части записи подтвержден' in result[0]
    assert data(result, 'v1:m:') == 'v1:m:' + meeting.id
    with pytest.raises(ValueError):
        click(db, check, '202')
    assert db.scalar(select(TelegramCommand)) is None


def test_private_notice_survives_restart_no_auto_start_or_disclosure():
    with Session.begin() as s:
        for user in ('101', '202', '303'):
            s.add(TelegramUser(user_id=user, chat_id=user))
        s.flush()
        card = seed(s, user='202', title='FOREIGN')
        sid = card.session_id
        busy = click(s, 'v2:liveconnect')
        watch = data(busy, 'v2:livewatch:')
        assert sid not in str(busy) and 'FOREIGN' not in str(busy)
        with pytest.raises(ValueError):
            click(s, watch, '303')
        cancel = data(click(s, watch), 'v2:livecancel:')
        click(s, watch)
        assert len(list(s.scalars(select(TelegramEvent)))) == 1
        with pytest.raises(ValueError):
            click(s, cancel, '303')
        click(s, cancel)
        new_cancel = data(click(s, watch), 'v2:livecancel:')
        assert cancel != new_cancel
        with pytest.raises(ValueError):
            click(s, cancel)
    with Session.begin() as s:
        card = s.get(TelegramCard, sid)
        card.snapshot = {'id': sid, 'status': 'failed', 'error_code': 'start_result_unknown'}
        live.check_notifications(s)
        assert not s.scalar(select(TelegramEvent).where(TelegramEvent.status == 'pending'))
        card.snapshot = {'id': sid, 'status': 'uploaded', '_agent_confirmed_at': now().timestamp()}
        live.check_notifications(s)
        live.check_notifications(s)
        queued = list(s.scalars(select(TelegramEvent).where(TelegramEvent.status == 'pending')))
        assert len(queued) == 1 and queued[0].payload['chat_id'] == '101'
        assert sid not in json.dumps(queued[0].payload)
        assert 'FOREIGN' not in str(queued[0].payload) and 'снова' in queued[0].payload['text']
        with pytest.raises(ValueError):
            click(s, watch)
        assert s.scalar(select(TelegramCommand)) is None


def test_pool_shows_count_only_and_wakes_on_any_release(db, monkeypatch):
    from app.db import RecorderRoute
    monkeypatch.setenv('MINUTES_RECORDERS','4')
    routes=[]
    for slot in range(1,5):
        row=RecorderRoute(session_id=str(uuid4()),slot=slot,active=True,room=str(slot),fingerprint='fixture')
        db.add(row)
        routes.append(row)
    db.flush()
    view=live.home(db,'101')
    assert '4 из 4' in str(view)
    assert all(r.session_id not in str(view) for r in routes)
    watch=data(click(db,'v2:liveconnect'),'v2:livewatch:')
    click(db,watch)
    live.check_notifications(db)
    assert not db.scalar(select(TelegramEvent).where(TelegramEvent.status=='pending'))
    routes[2].active=False
    db.flush()
    live.check_notifications(db)
    db.flush()
    assert '3 из 4' in str(live.home(db,'101'))
    assert 'livewatch' not in str(click(db,'v2:liveconnect'))
    notices=list(db.scalars(select(TelegramEvent).where(TelegramEvent.status=='pending')))
    assert len(notices)==1 and notices[0].user_id=='101'
    assert not db.scalar(select(TelegramCommand))
