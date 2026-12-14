from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4
import httpx
import pytest
from sqlalchemy import select,func
from app import recording_supervision as sup,telegram_ui as ui
from app.db import Session,RecordingSupervision,TelegramEvent,TelegramCommand,TelegramDialog,now
from app.telegram import poll_interface,dispatch_interface

class Bot:
    def __init__(self):self.updates=[];self.sent=[];self.n=0
    def call(self,method,payload):
        if method=='getUpdates':return self.updates
        self.sent.append((method,payload));return {'message_id':100+len(self.sent)}
    def enter(self,user,text='/start',callback=None):
        self.n+=1;m={'message_id':1,'chat':{'id':user,'type':'private'},'from':{'id':user},'text':text}
        u={'update_id':self.n,'message':m}
        if callback:u={'update_id':self.n,'callback_query':{'id':str(self.n),'from':{'id':user},'message':m,'data':callback}}
        self.updates=[u];poll_interface(self,False,{'101','202','303'})
    def deliver(self):
        while dispatch_interface(self):pass
    def prompt(self,user,sid,op='dur_stop'):
        start=len(self.sent)
        self.enter(user,callback=f'v1:{op}:{sid}:0')
        self.deliver()
        messages=[payload for _,payload in self.sent[start:] if payload.get('chat_id')==str(user)]
        prompt=messages[-1]
        assert sid[:8] in prompt['text'] and 'МСК' in prompt['text']
        yes=prompt['reply_markup']['inline_keyboard'][0][0]['callback_data']
        assert yes.startswith('v2:ops_yes:') and len(yes.encode())<=64
        return yes

@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv('MINUTES_RECORDING_OPERATORS','101,202')
    bot=Bot()
    for user in (101,202,303):bot.enter(user)
    states=[{'id':str(uuid4()),'status':'recording','recording_started_at':now().timestamp()-5401}]
    stops=[]
    def request(r):
        if r.url.path.endswith('/sessions'):return httpx.Response(200,json=states)
        sid=r.url.path.split('/')[-2] if r.method=='POST' else r.url.path.split('/')[-1]
        state=next(x for x in states if x['id']==sid)
        if r.method=='POST':stops.append(sid);state['status']='stopping'
        return httpx.Response(200,json=state)
    with httpx.Client(transport=httpx.MockTransport(request)) as client:yield bot,states,stops,client


def notices():
    with Session() as s:return list(s.scalars(select(TelegramEvent).where(TelegramEvent.event_key.like('duration:%'))))


def test_strict_threshold_two_recipients_no_answer_restart(setup,monkeypatch):
    bot,states,stops,client=setup;at=now();states[0]['recording_started_at']=at.timestamp()-5400
    monkeypatch.setattr(sup,'now',lambda:at);sup.watch(client);assert not notices()
    monkeypatch.setattr(sup,'now',lambda:at+timedelta(microseconds=1));sup.watch(client);sup.watch(client)
    events=notices();assert len(events)==2 and {e.user_id for e in events}=={'101','202'}
    for e in events:
        assert 'Без ответа запись продолжится' in e.payload['text']
        assert [row[0]['text'] for row in e.payload['reply_markup']['inline_keyboard']]==['Напомнить через 90 мин','Завершить…']
    bot.deliver();assert stops==[]
    with Session() as s:assert s.scalar(select(func.count()).select_from(TelegramCommand))==0


def test_extend_invalidates_both_old_buttons_and_repeats_after_default(setup,monkeypatch):
    bot,states,stops,client=setup;sup.watch(client);sid=states[0]['id'];at=now()
    bot.enter(101,callback=f'v1:dur_extend:{sid}:0')
    bot.enter(202,callback=f'v1:dur_stop:{sid}:0')
    with Session() as s:
        row=s.get(RecordingSupervision,sid);assert row.generation==1
        due=row.due_at;assert 5399<(due-at).total_seconds()<5402
        assert s.scalar(select(func.count()).select_from(TelegramCommand))==0
    monkeypatch.setattr(sup,'now',lambda:due);sup.watch(client);assert len(notices())==2
    monkeypatch.setattr(sup,'now',lambda:due+timedelta(seconds=1));sup.watch(client);assert len(notices())==4
    assert stops==[]


def test_two_operators_race_single_command_and_late_terminal_no_stop(setup):
    bot,states,stops,client=setup;sup.watch(client);sid=states[0]['id']
    prompts={str(user):bot.prompt(user,sid) for user in (101,202)}
    assert not ui.command_one(client)
    def click(user,uid):
        with Session.begin() as s:
            try:sup.callback(s,user,'ops_yes',prompts[user].split(':'),uid,lambda *a:None)
            except ValueError:return 'stale'
        return 'accepted'
    with ThreadPoolExecutor(2) as pool:
        a=pool.submit(click,'101',1001);b=pool.submit(click,'202',1002)
        assert sorted([a.result(),b.result()])==['accepted','stale']
    with Session() as s:assert s.scalar(select(func.count()).select_from(TelegramCommand))==1
    states[0]['status']='uploaded';assert ui.command_one(client);assert stops==[]
    assert not ui.command_one(client)


def test_stop_repeat_and_overlapping_session_untouched(setup):
    bot,states,stops,client=setup
    states.append({'id':str(uuid4()),'status':'recording','recording_started_at':now().timestamp()-5402})
    sup.watch(client);sid=states[0]['id']
    bot.enter(303,callback=f'v1:dur_stop:{sid}:0')
    with Session() as s:assert not s.get(TelegramDialog,'303')
    yes=bot.prompt(202,sid)
    bot.enter(101,callback=yes);bot.enter(303,callback=yes)
    assert not ui.command_one(client)
    bot.enter(202,callback=yes);bot.enter(202,callback=yes)
    assert ui.command_one(client);assert not ui.command_one(client)
    assert stops==[sid] and states[1]['status']=='recording'
    with Session() as s:assert not s.get(TelegramDialog,'202')


def test_manual_stop_before_threshold_requires_confirmation_and_freshness(setup):
    bot,states,stops,client=setup;states[0]['recording_started_at']=now().timestamp()-1;sup.watch(client)
    sid=states[0]['id'];bot.enter(202,callback='v1:ops');bot.deliver()
    assert bot.sent[-1][1]['reply_markup']['inline_keyboard'][0][0]['callback_data']==f'v1:ops_stop:{sid}:0'
    yes=bot.prompt(202,sid,'ops_stop')
    bot.enter(202,callback=f'v1:ops_confirm:{sid}:0');assert not ui.command_one(client)
    bot.enter(202,callback=yes);assert ui.command_one(client);assert stops==[sid]


def test_stale_or_wrong_generation_button_no_command(setup):
    bot,states,stops,client=setup;sup.watch(client);sid=states[0]['id']
    with Session.begin() as s:s.get(RecordingSupervision,sid).observed_at=now()-timedelta(seconds=16)
    bot.enter(101,callback=f'v1:dur_stop:{sid}:0');bot.enter(202,callback=f'v1:dur_stop:{sid}:99')
    assert not ui.command_one(client) and not stops


@pytest.mark.parametrize('change',['expired','cancel','replaced','stale','extended','stopped','different_start'])
def test_prompt_is_single_use_and_bound_to_active_session(setup,change):
    bot,states,stops,client=setup;sup.watch(client);sid=states[0]['id']
    yes=bot.prompt(202,sid)
    with Session.begin() as s:
        d=s.get(TelegramDialog,'202')
        assert 0<(d.expires_at-now()).total_seconds()<=sup.CONFIRM_SECONDS
        row=s.get(RecordingSupervision,sid)
        if change=='expired':d.expires_at=now()-timedelta(seconds=1)
        if change=='stale':row.observed_at=now()-timedelta(seconds=16)
        if change=='stopped':row.observed_status='stopping'
        if change=='different_start':row.started_at+=timedelta(seconds=5)
    if change=='cancel':bot.enter(202,callback='v1:cancel')
    if change=='replaced':assert bot.prompt(202,sid,'ops_stop')!=yes
    if change=='extended':bot.enter(101,callback=f'v1:dur_extend:{sid}:0')
    bot.enter(202,callback=yes)
    sup.watch(client)
    bot.enter(202,callback=yes)
    with Session() as s:assert s.scalar(select(func.count()).select_from(TelegramCommand))==0
    assert not stops


@pytest.mark.parametrize('status',['pending','done'])
def test_owner_stop_since_prompt_blocks_operator_stop(setup,status):
    bot,states,stops,client=setup;sup.watch(client);sid=states[0]['id']
    yes=bot.prompt(101,sid)
    with Session.begin() as s:
        s.add(TelegramCommand(user_id='303',kind='stop',update_id=1234,status=status,body={'session_id':sid}))
    bot.enter(101,callback=yes)
    bot.enter(202,callback='v1:ops');bot.deliver()
    assert 'Нет подтвержд' in bot.sent[-1][1]['text']
    with Session() as s:
        assert [cmd.kind for cmd in s.scalars(select(TelegramCommand))]==['stop']
        assert s.get(RecordingSupervision,sid).decision=='open'


def test_dispatch_checks_recording_identity_again(setup):
    bot,states,stops,client=setup;sup.watch(client);sid=states[0]['id']
    yes=bot.prompt(101,sid)
    bot.enter(101,callback=yes)
    states[0]['recording_started_at']+=1
    assert ui.command_one(client)
    assert not stops
