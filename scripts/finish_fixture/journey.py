"""Real Telegram handlers/queues -> HTTP API -> Chromium recorder -> import DB.

Only Telegram transport, Telemost DOM/media and elapsed clocks are fixtures.
The internal Compose network has no published ports, production data or egress.
"""
import json
import os
import time

import httpx
from sqlalchemy import select,func
from app import telegram_ui as ui
from app.db import (Base,engine,Session,TelegramCommand,TelegramDialog,TelegramCard,
                    RecordingImport,Meeting)
from app.telegram import poll_interface,dispatch_interface


class Bot:
    def __init__(self):self.number=0;self.updates=[];self.messages=[]
    def call(self,method,payload):
        if method=='getUpdates':return self.updates
        if method in {'sendMessage','editMessageText'}:self.messages.append(payload)
        return {'message_id':self.number+100}
    def enter(self,text='',callback=None):
        self.number+=1
        m={'message_id':10,'chat':{'id':101,'type':'private'},'from':{'id':101},'text':text}
        u={'update_id':self.number,'message':m}
        if callback:u={'update_id':self.number,'callback_query':{'id':str(self.number),'from':{'id':101},'message':m,'data':callback}}
        self.updates=[u];poll_interface(self,False,{'101'})
    def confirm(self, data):
        self.enter(callback=data)
        self.deliver()
        yes=next(b['callback_data'] for row in self.messages[-1]['reply_markup']['inline_keyboard']
                 for b in row if b['callback_data'].startswith('v2:confirm:'))
        self.enter(callback=yes)
    def deliver(self):
        while dispatch_interface(self):pass


def wait_terminal(client,sid,bot,mode,allow_manual=True):
    deadline=time.monotonic()+105;manual=False;repeated=False
    while time.monotonic()<deadline:
        state=client.get(ui.API+'/api/telemost/sessions/'+sid).raise_for_status().json()
        if state['status'] in ui.TERMINAL:
            if mode=='complete':assert repeated,'Fixture did not exercise repeated finishing'
            return state
        if mode=='complete' and state['status']=='finishing' and not repeated:
            for _ in range(2):
                bot.enter(callback='v1:stop_yes:'+sid);assert not ui.command_one(client)
            repeated=True
        elapsed=time.time()-(state.get('recording_started_at') or time.time())
        if mode in {'outage','disabled'} and allow_manual and elapsed>=30 and not manual:
            assert state['status']=='recording','Unknown UI caused automatic departure'
            ui.watch_cards(client);bot.deliver()
            bot.confirm('v1:stop:'+sid);assert ui.command_one(client);manual=True
        time.sleep(.2)
    raise AssertionError('fixture_finish_timeout:'+mode)


def finished_audio(client,sid):
    for _ in range(50):
        evidence=client.get('http://telemost-agent:8090/fixture/evidence/'+sid).raise_for_status().json()
        if evidence['browser_closed'] and evidence['task_finished']:
            assert evidence['audio_seconds']>1 and evidence['bytes']>0 and evidence['checkpoint_parts']>0
            return evidence
        time.sleep(.2)
    raise AssertionError('fixture_browser_cleanup_unconfirmed')


Base.metadata.create_all(engine)
bot=Bot();results=[]
with httpx.Client(timeout=15,trust_env=False) as client:
    modes=os.environ.get('FINISH_MODES','complete,return,unknown,outage,partial,lost_ack').split(',')
    assert modes and len(set(modes))==len(modes) and set(modes)<={'complete','return','unknown','outage','partial','lost_ack','disabled'}
    for mode in modes:
        print(json.dumps({'event':'started','mode':mode}),flush=True)
        bot.enter('https://telemost.yandex.ru/j/fixture_'+mode)
        with Session() as s:
            d=s.get(TelegramDialog,'101')
            if not d:raise AssertionError('fixture_dialog_missing:'+mode)
            revision=d.revision
        bot.enter(callback='v2:launch:'+revision)
        with Session() as s:sid=s.scalar(select(TelegramCommand).where(TelegramCommand.update_id==bot.number)).id
        assert ui.command_one(client)
        if mode=='complete':
            # Combined candidate: exercise admission through Telegram while the
            # real Chromium recorder is running, then finish that same session.
            deadline=time.monotonic()+30
            while True:
                current=client.get(ui.API+'/api/telemost/sessions/'+sid).raise_for_status().json()
                if current['status']=='recording':break
                assert time.monotonic()<deadline,'fixture_recording_start_timeout'
                time.sleep(.1)
            ui.watch_cards(client);bot.deliver()
            with Session() as s:before_commands=s.scalar(select(func.count()).select_from(TelegramCommand))
            bot.enter('https://telemost.yandex.ru/j/fixture_complete');bot.deliver()
            with Session() as s:
                assert s.get(TelegramDialog,'101') is None
                assert s.scalar(select(func.count()).select_from(TelegramCommand))==before_commands
            bot.enter('https://telemost.yandex.ru/j/fixture_busy')
            with Session() as s:revision=s.get(TelegramDialog,'101').revision
            bot.enter(callback='v2:launch:'+revision)
            with Session() as s:busy=s.scalar(select(TelegramCommand).where(TelegramCommand.update_id==bot.number)).id
            assert ui.command_one(client)
            ui.watch_cards(client);bot.deliver();ui.watch_cards(client)
            with Session() as s:
                card=s.get(TelegramCard,busy)
                assert card.settled and card.snapshot['error_code']=='agent_busy'
                assert s.get(TelegramCommand,busy).status=='failed'
                assert s.get(RecordingImport,busy) is None
            assert any('Резервный рекордер не подключён' in m.get('text','') for m in bot.messages)
            assert client.get(ui.API+'/api/telemost/sessions/'+sid).raise_for_status().json()['status']=='recording'
            assert client.get(ui.API+'/api/telemost/sessions/'+busy).status_code==404
            print(json.dumps({'event':'passed','mode':'combined_admission',
                              'same_link_reused':True,'different_link':'agent_busy',
                              'active_recording_preserved':True}),flush=True)
        state=wait_terminal(client,sid,bot,mode)
        duration=time.time()-state['recording_started_at']
        if mode in {'return','unknown'}:assert duration>=32,'The continuity timer was not reset'
        if mode in {'outage','disabled'}:assert state['end_reason']=='user_stop'
        else:assert state['end_reason']=='known_empty_120s'
        if mode in {'partial','outage'}:
            assert state['status']=='partial_saved' and state['recording_complete'] is False
            with Session() as s:assert s.get(RecordingImport,sid) is None
            finished_audio(client,sid)
            # Explicit owner action is required for recovered incomplete audio.
            ui.watch_cards(client);bot.deliver()
            bot.confirm('v2:partial:'+sid);assert ui.command_one(client)
            state=wait_terminal(client,sid,bot,mode,allow_manual=False)
        assert state['status']=='uploaded',state.get('error_code')
        evidence=finished_audio(client,sid)
        ui.watch_cards(client);bot.deliver()
        with Session() as s:
            receipt=s.get(RecordingImport,sid)
            assert receipt and receipt.complete==(mode not in {'partial','outage'})
            mid=receipt.meeting_id
            assert s.get(Meeting,mid).status=='queued'  # No STT/AI workers run here.
            assert s.get(TelegramCard,sid).snapshot['status']=='uploaded'
            assert receipt.recording_sha256==evidence['sha256']
            before=s.scalar(select(func.count()).select_from(Meeting))
        for _ in range(2):
            bot.enter(callback='v1:stop_yes:'+sid);assert not ui.command_one(client)
        # Repeated import request after completion is rejected; receipt remains.
        bot.enter(callback='v1:retry_yes:'+sid);assert not ui.command_one(client)
        ui.watch_cards(client);bot.deliver()
        with Session() as s:
            assert s.scalar(select(func.count()).select_from(Meeting))==before
            assert s.get(RecordingImport,sid).meeting_id==mid
        again=client.get('http://telemost-agent:8090/fixture/evidence/'+sid).raise_for_status().json()
        assert again['sha256']==evidence['sha256']
        if mode=='lost_ack':assert evidence['lost_ack_injected']
        results.append({'mode':mode,'status':state['status'],'reason':state['end_reason'],
                        'complete':state['recording_complete'],'imports':1,
                        'repeat_preserves_file':True,**evidence})
        print(json.dumps({'event':'passed',**results[-1]}),flush=True)
print(json.dumps({'status':'passed','scope':'isolated_fixture_journey','cases':results}),flush=True)
