"""Telegram entry -> durable queue -> real API -> real recorder admission -> cards.

Only Telegram transport, HTTP wiring and browser/media are synthetic. PostgreSQL,
handlers, recorder admission, stop, queue dispatch and ownership run unchanged.
No production network, credentials, recordings or models are used.
"""
import asyncio
import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select

from app import api, telegram_ui as ui
from app.db import (Session, TelegramCard, TelegramCommand, TelegramDialog,
                    TelegramEvent, TelegramResource, now)
from app.telegram import poll_interface, dispatch_interface
from integrations.telemost import service

LINK_A='https://telemost.yandex.ru/j/synthetic_a'
LINK_B='https://telemost.yandex.ru/j/synthetic_b'


class Bot:
    def __init__(self): self.updates=[]; self.calls=[]; self.number=0
    def call(self, method, payload):
        if method=='getUpdates': return self.updates
        self.calls.append((method,payload))
        return {'message_id':100+len(self.calls)}
    def enter(self, text='', callback=None, user=101):
        self.number+=1
        msg={'message_id':10,'chat':{'id':user,'type':'private'},'from':{'id':user},'text':text}
        u={'update_id':self.number,'message':msg}
        if callback:
            u={'update_id':self.number,'callback_query':{'id':str(self.number),'from':{'id':user},'message':msg,'data':callback}}
        self.updates=[u]
        poll_interface(self,False,{'101','202'})
    def launch(self, link=LINK_A, user=101):
        self.enter(link,user=user)
        with Session() as s: revision=s.get(TelegramDialog,str(user)).revision
        self.enter(callback='v2:launch:'+revision,user=user)
        with Session() as s:
            return s.scalar(select(TelegramCommand).where(TelegramCommand.update_id==self.number)).id
    def stop(self, sid):
        self.enter(callback='v1:stop:'+sid)
        with Session() as s:
            view=s.scalar(select(TelegramEvent).where(TelegramEvent.event_key=='update:'+str(self.number))).payload
            action=view['reply_markup']['inline_keyboard'][0][0]['callback_data']
        assert action.startswith('v2:confirm:')
        self.enter(callback=action)
    def deliver(self):
        while dispatch_interface(self): pass


@pytest.fixture
def journey(client, monkeypatch, tmp_path):
    service.sessions.clear(); service.tasks.clear(); service.stops.clear()
    monkeypatch.setattr(service,'DATA',tmp_path)
    original=httpx.AsyncClient
    routes=[]
    def routed(**kwargs):
        dest=kwargs.get('base_url','')
        if dest=='http://telemost-agent:8090':
            routes.append('primary')
            return original(transport=httpx.ASGITransport(app=service.app),**kwargs)
        assert not dest
        return original(transport=httpx.ASGITransport(app=api.app),**kwargs)
    monkeypatch.setattr(httpx,'AsyncClient',routed)
    async def synthetic_capture(sid):
        try:
            (tmp_path/sid/'fixture-audio').write_bytes(b'synthetic-preserved-audio')
            service.persist(sid,status='recording',chunks=1,capture_health='healthy')
            await service.stops[sid].wait()
            service.persist(sid,status='partial_saved',recording_complete=False,
                            recording_file='fixture-audio',error_code='synthetic_capture_ended')
        finally:
            service.tasks.pop(sid,None); service.stops.pop(sid,None)
    monkeypatch.setattr(service,'run',synthetic_capture)
    yield client, Bot(), tmp_path, routes
    for sid in list(service.stops):
        client.post('/api/telemost/sessions/'+sid+'/stop',json={})
    service.sessions.clear(); service.tasks.clear(); service.stops.clear()


def state(sid):
    with Session() as s:return s.get(TelegramCard,sid).snapshot


def test_same_link_opens_existing_card_pending_and_recording(journey):
    client,bot,root,routes=journey
    sid=bot.launch()
    bot.enter(LINK_A)  # Before the dispatcher has made any network request.
    with Session() as s:
        assert s.get(TelegramDialog,'101') is None
        assert s.scalar(select(func.count()).select_from(TelegramCommand))==1
    assert not routes
    assert ui.command_one(client)
    ui.watch_cards(client); bot.deliver()
    bot.enter(LINK_A); bot.deliver()
    with Session() as s:
        assert s.get(TelegramDialog,'101') is None
        assert s.scalar(select(func.count()).select_from(TelegramCommand))==1
    assert state(sid)['status']=='recording'
    assert list(service.sessions)==[sid]
    assert any('Идёт запись' in p.get('text','') for _,p in bot.calls)
    assert (root/sid/'fixture-audio').read_bytes()==b'synthetic-preserved-audio'


def test_different_meeting_reports_real_busy_once_and_preserves_recording(journey):
    client,bot,root,routes=journey
    first=bot.launch(); ui.command_one(client); ui.watch_cards(client); bot.deliver()
    second=bot.launch(LINK_B); ui.command_one(client); ui.watch_cards(client); bot.deliver()
    ui.watch_cards(client)
    with Session() as s:
        assert s.get(TelegramCommand,second).status=='failed'
        assert s.get(TelegramCard,second).settled
        assert not s.scalar(select(TelegramEvent).where(TelegramEvent.event_key=='command-error:'+second))
        event=s.scalar(select(TelegramEvent).where(TelegramEvent.card_id==second))
        assert 'Резервный рекордер не подключён' in event.payload['text']
        assert 'v1:session:'+first in json.dumps(event.payload)
    assert state(second)['error_code']=='agent_busy'
    assert service.sessions[first]['status']=='recording' and second not in service.sessions
    assert set(routes)=={'primary'}
    bot.enter(callback='v1:session:'+second); bot.deliver()
    assert (root/first/'fixture-audio').read_bytes()==b'synthetic-preserved-audio'
    bot.stop(first); ui.command_one(client); ui.watch_cards(client); bot.deliver(); ui.watch_cards(client)
    assert state(first)['status']=='partial_saved'
    assert (root/first/'fixture-audio').read_bytes()==b'synthetic-preserved-audio'


def test_same_link_owned_by_other_user_is_not_disclosed_or_reused(journey):
    client,bot,root,routes=journey
    first=bot.launch(); ui.command_one(client); ui.watch_cards(client); bot.deliver()
    second=bot.launch(user=202); ui.command_one(client); ui.watch_cards(client); bot.deliver()
    with Session() as s:
        payloads=json.dumps([e.payload for e in s.scalars(select(TelegramEvent).where(TelegramEvent.user_id=='202'))])
        assert first not in payloads
        assert s.get(TelegramResource,('session',first)).user_id=='101'
    assert state(second)['error_code']=='agent_busy'
    assert list(service.sessions)==[first]


@pytest.mark.parametrize('detail,code',[
    ('Ключ запуска использован с другими параметрами','start_key_conflict'),
    ('PRIVATE unexpected upstream content','start_conflict'),
])
def test_nonbusy_conflict_is_not_reported_as_busy_or_leaked(client,detail,code):
    bot=Bot();sid=bot.launch()
    def response(request):
        return httpx.Response(404) if request.method=='GET' else httpx.Response(409,json={'detail':detail})
    with httpx.Client(transport=httpx.MockTransport(response)) as transport:
        ui.command_one(transport); ui.watch_cards(transport);bot.deliver();ui.watch_cards(transport)
    assert state(sid)['error_code']==code
    with Session() as s:
        assert s.get(TelegramCard,sid).settled
        texts=json.dumps([e.payload for e in s.scalars(select(TelegramEvent))],ensure_ascii=False)
        assert 'PRIVATE' not in texts and 'Ассистент занят' not in texts


def test_confirmed_terminal_session_allows_new_launch(journey):
    client,bot,root,routes=journey
    first=bot.launch();ui.command_one(client);ui.watch_cards(client)
    assert state(first)["status"]=="recording"
    bot.stop(first);ui.command_one(client);ui.watch_cards(client);bot.deliver()
    assert state(first)['status']=='partial_saved'
    second=bot.launch()
    assert second!=first
    assert (root/first/'fixture-audio').exists()


def test_uncertain_snapshot_reopens_card_without_second_launch(client):
    bot=Bot();sid=bot.launch()
    with Session.begin() as s:
        s.get(TelegramCommand,sid).status='failed'
        s.get(TelegramCard,sid).snapshot={'id':sid,'status':'failed','error_code':'start_result_unknown'}
    bot.enter(LINK_A);bot.deliver()
    with Session() as s:
        assert s.get(TelegramDialog,'101') is None
        assert s.scalar(select(func.count()).select_from(TelegramCommand))==1


def test_lost_start_reply_reconciles_real_recorder_without_duplicate(journey):
    client,bot,root,routes=journey
    sid=bot.launch()
    class LostReply:
        def get(self,*args,**kwargs):return client.get(*args,**kwargs)
        def post(self,*args,**kwargs):
            response=client.post(*args,**kwargs)
            assert response.status_code==202
            raise httpx.ReadTimeout('synthetic lost reply')
    ui.command_one(LostReply())
    bot.enter(LINK_A)
    with Session.begin() as s:
        cmd=s.get(TelegramCommand,sid)
        assert cmd.status=='pending'
        cmd.next_attempt=now()
        assert s.scalar(select(func.count()).select_from(TelegramCommand))==1
    ui.command_one(client);ui.watch_cards(client);bot.deliver()
    with Session() as s:assert s.get(TelegramCommand,sid).status=='done'
    assert list(service.sessions)==[sid]
    assert state(sid)['status']=='recording'
    assert (root/sid/'fixture-audio').read_bytes()==b'synthetic-preserved-audio'


def test_refresh_failure_preserves_recording_until_confirmed_final_state(journey,monkeypatch):
    client,bot,root,routes=journey
    sid=bot.launch();ui.command_one(client);ui.watch_cards(client);bot.deliver()
    async def unavailable(*args,**kwargs):
        from fastapi import HTTPException
        raise HTTPException(503,'synthetic unavailable')
    with monkeypatch.context() as patch:
        patch.setattr(api,'telemost_request',unavailable)
        bot.enter(callback='v1:session:'+sid)
        ui.watch_cards(client);bot.deliver()
        assert state(sid)['status']=='recording' and state(sid)['_agent_issue']=='unavailable'
    assert (root/sid/'fixture-audio').read_bytes()==b'synthetic-preserved-audio'
    bot.stop(sid);ui.command_one(client);ui.watch_cards(client);bot.deliver();ui.watch_cards(client)
    with Session() as s:assert s.get(TelegramCard,sid).settled
    assert state(sid)['status']=='partial_saved' and not state(sid).get('_agent_issue')
    assert (root/sid/'fixture-audio').read_bytes()==b'synthetic-preserved-audio'


@pytest.mark.parametrize('arrived_after_form',[False,True])
def test_owned_calendar_repeat_uses_frozen_link_even_after_event_edit(client,arrived_after_form,monkeypatch):
    from app.db import CalendarOccurrence, CalendarSubscription, now
    bot=Bot();bot.enter('/start')
    if arrived_after_form:bot.enter(LINK_A)
    sid=str(uuid4())
    with Session.begin() as s:
        sub=CalendarSubscription(owner='local',username='synthetic',credential='synthetic',calendar_href='/synthetic',title='Synthetic')
        s.add(sub);s.flush()
        monkeypatch.setenv('MINUTES_CALENDAR_RECOVERY_OWNERS_JSON',json.dumps({sub.id:'101'}))
        s.add(CalendarOccurrence(subscription_id=sub.id,event_key='synthetic',uid='synthetic',recurrence_id='',title='Synthetic',
            url=LINK_B,starts_at=now(),session_id=sid,start_request={'url':LINK_A}))
        s.add(TelegramResource(kind='session',resource_id=sid,user_id='101'))
        s.add(TelegramCard(session_id=sid,user_id='101',snapshot={'id':sid,'status':'recording','title':'Synthetic calendar'}))
    if arrived_after_form:
        with Session() as s:revision=s.get(TelegramDialog,'101').revision
        bot.enter(callback='v2:launch:'+revision)
    else:bot.enter(LINK_A)
    bot.deliver()
    with Session() as s:
        assert s.get(TelegramDialog,'101') is None
        assert s.scalar(select(func.count()).select_from(TelegramCommand))==0
    assert any('Synthetic calendar' in p.get('text','') for _,p in bot.calls)
