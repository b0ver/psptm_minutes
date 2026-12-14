"""HTTP staging journey: dual Telegram decision and ReCap -> shared Minutes DB."""
import json,tempfile,time,wave,io
from pathlib import Path
from uuid import UUID
import httpx
from sqlalchemy import select,func
from app import telegram_ui as ui,recording_supervision as sup
from app.db import Session,TelegramCommand,TelegramEvent,RecordingImport,Meeting
from app.telegram import poll_interface,dispatch_interface
from app.recap_bridge.http_port import QueuedBridge,MinutesPort
from app.recap_bridge.gateway import handle,principal

class Bot:
    def __init__(self):
        with Session() as s:self.n=(s.scalar(select(func.max(TelegramCommand.update_id))) or 0)+10000
        self.updates=[];self.messages=[]
    def call(self,method,payload):
        if method=='getUpdates':return self.updates
        self.messages.append(payload);return {'message_id':self.n+100}
    def enter(self,user,text='/start',callback=None):
        self.n+=1;m={'message_id':1,'from':{'id':user},'chat':{'id':user,'type':'private'},'text':text}
        u={'update_id':self.n,'message':m}
        if callback:u={'update_id':self.n,'callback_query':{'id':str(self.n),'from':{'id':user},'message':m,'data':callback}}
        self.updates=[u];poll_interface(self,False,{'101','202','303'})
    def deliver(self):
        while dispatch_interface(self):pass
    def button(self,user,op):
        self.deliver()
        return next(button['callback_data'] for message in reversed(self.messages)
                    if message.get('chat_id')==str(user)
                    for row in message.get('reply_markup',{}).get('inline_keyboard',[])
                    for button in row if f':{op}:' in button['callback_data'])

bot=Bot()
for user in (101,202,303):bot.enter(user)
with httpx.Client(timeout=20,trust_env=False) as client:
    bot.enter(303,'https://telemost.yandex.ru/j/fixture_complete')
    bot.enter(303,callback=bot.button(303,'launch'))
    with Session() as s:sid=s.scalar(select(TelegramCommand).where(TelegramCommand.update_id==bot.n)).id
    assert ui.command_one(client)
    for _ in range(100):
        state=client.get(ui.API+'/api/telemost/sessions/'+sid).raise_for_status().json()
        if state['status']=='recording':break
        time.sleep(.1)
    assert state['status']=='recording';time.sleep(2)
    class Clock:
        def get(self,url):
            response=client.get(url);response.raise_for_status();states=response.json()
            for st in (states if isinstance(states,list) else [states]):
                if st.get('recording_started_at'):st['recording_started_at']-=5401
            return httpx.Response(200,json=states,request=response.request)
        def post(self,*args,**kwargs):return client.post(*args,**kwargs)
    sup.watch(Clock());bot.deliver()
    with Session() as s:
        events=list(s.scalars(select(TelegramEvent).where(TelegramEvent.event_key.like('duration:'+sid+':%'))))
        assert len(events)==2 and {e.user_id for e in events}=={'101','202'}
    bot.enter(202,callback=bot.button(202,'dur_stop'))
    assert not ui.command_one(Clock())
    yes=bot.button(202,'ops_yes')
    bot.enter(202,callback=yes)
    bot.enter(202,callback=yes)
    bot.enter(101,callback=f'v1:dur_extend:{sid}:0')
    assert ui.command_one(Clock());assert not ui.command_one(Clock())
    for _ in range(300):
        state=client.get(ui.API+'/api/telemost/sessions/'+sid).raise_for_status().json()
        if state['status']=='uploaded':break
        time.sleep(.1)
    assert state['status']=='uploaded' and state['end_reason']=='user_stop'
    sup.watch(Clock());bot.deliver()
    audio=client.get('http://telemost-agent:8090/fixture/evidence/'+sid).raise_for_status().json()
    assert audio['audio_seconds']>1
    with Session() as s:
        assert s.get(RecordingImport,sid)
        assert s.scalar(select(func.count()).select_from(TelegramCommand).where(TelegramCommand.kind=='operator_stop'))==1
        assert s.scalar(select(func.count()).select_from(TelegramEvent).where(TelegramEvent.event_key.like('duration-final:'+sid+':%')))==2
    print(json.dumps({'case':'dual_operator_http_stop','status':'passed','commands':1,'imports':1,'audio_seconds':audio['audio_seconds']}),flush=True)

with tempfile.TemporaryDirectory() as directory,httpx.Client(base_url='http://recap-ingress:8081',headers={'Authorization':'Bearer synthetic-rel06-bridge-key-not-a-secret-0000'},trust_env=False,timeout=20) as http:
    class LostReply:
        def __init__(self):self.lost=False
        def get(self,*a,**kw):return http.get(*a,**kw)
        def post(self,*a,**kw):
            response=http.post(*a,**kw);response.raise_for_status()
            if not self.lost:self.lost=True;raise httpx.ReadTimeout('synthetic')
            return response
    b=QueuedBridge(Path(directory),UUID(int=17),'101','tldr',lambda u:principal(u,'101'),None,MinutesPort(LostReply()))
    buf=io.BytesIO()
    with wave.open(buf,'wb') as w:w.setparams((1,2,16000,0,'NONE','none'));w.writeframes(bytes(32000))
    data=buf.getvalue();update={'message':{'from':{'id':101},'chat':{'id':101,'type':'private'},'document':{'file_id':'fixture','file_unique_id':'rel06_fixture','file_name':'synthetic.wav','file_size':len(data)}}}
    from app.recap_bridge.core import Rejected
    try:handle(update,'101',b,lambda *a:None,lambda fid:data)
    except Rejected as e:assert str(e)=='submission_uncertain'
    else:raise AssertionError('lost_ack_not_injected')
    handle(update,'101',b,lambda *a:None,lambda fid:data)
    handle(update,'101',b,lambda *a:None,lambda fid:data)
    key=b._uuid('rel06_fixture')
    with Session.begin() as s:
        receipt=s.get(RecordingImport,key);assert receipt
        m=s.get(Meeting,receipt.meeting_id);assert m.status=='queued'
        assert s.scalar(select(func.count()).select_from(RecordingImport).where(RecordingImport.session_id==key))==1
        m.status='failed';m.error_code='synthetic_stt_failure'
    assert b.result(update,'rel06_fixture').status=='failed'
    assert b.result(update,'rel06_fixture').content is None
    print(json.dumps({'case':'recap_real_http_shared_queue','status':'passed','imports':1,'lost_ack_reconciled':True,'terminal_stt_failure':True,'gpu_started':False}),flush=True)
