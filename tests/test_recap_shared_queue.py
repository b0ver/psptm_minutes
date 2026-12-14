from pathlib import Path
from uuid import UUID,uuid4
import io,wave
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select,func
from app.recap_ingress import app
from app.recap_bridge.core import Principal,Rejected
from app.recap_bridge.http_port import MinutesPort,QueuedBridge
from app.recap_bridge.gateway import handle
from app.db import Session,Meeting,RecordingImport,MeetingAnalysis,MeetingReport,TelegramResource,RecapImport

@pytest.fixture
def ingress(monkeypatch,tmp_path):
    key=tmp_path/'key';key.write_text('x'*40)
    monkeypatch.setenv('RECAP_BRIDGE_KEY_FILE',str(key));monkeypatch.setenv('RECAP_OWNER','101');monkeypatch.setenv('RECAP_NAMESPACE',str(UUID(int=17)))
    with TestClient(app,headers={'Authorization':'Bearer '+'x'*40}) as c:yield c


def bridge(tmp_path,c):
    directory=tmp_path/'registry';directory.mkdir(mode=0o700,exist_ok=True)
    return QueuedBridge(directory,UUID(int=17),'101','tldr',lambda p:p,None,MinutesPort(c))


def wav():
    out=io.BytesIO()
    with wave.open(out,'wb') as w:w.setparams((1,2,16000,0,'NONE','none'));w.writeframes(bytes(32000))
    return out.getvalue()

GOOD=Principal('recap','101',True,True)


def test_actual_http_ingress_shared_queue_replay_worker_and_scoped_report(ingress,tmp_path):
    b=bridge(tmp_path,ingress);first=b.submit(GOOD,'synthetic1','.wav',wav())
    assert b.submit(GOOD,'synthetic1','.wav',wav())==first
    with Session() as s:
        assert s.scalar(select(func.count()).select_from(Meeting))==1
        assert s.scalar(select(func.count()).select_from(RecordingImport))==1
        assert s.scalar(select(func.count()).select_from(MeetingAnalysis))==1
        assert s.scalar(select(func.count()).select_from(TelegramResource))==0
        assert s.get(Meeting,first.meeting_id).status=='queued'
    from app.worker import process_one
    assert process_one(transcriber=lambda path:[{'start':0,'end':1,'text':'synthetic'}],extractor=lambda x:('synthetic',[]))
    with Session.begin() as s:
        r=s.scalar(select(MeetingReport).where(MeetingReport.meeting_id==first.meeting_id));r.status='ready';r.content='Synthetic report'
    assert b.result(GOOD,'synthetic1').content=='Synthetic report'
    assert ingress.get('/api/meetings').status_code==404
    assert ingress.get('/result/'+str(uuid4())).status_code==404
    assert ingress.get('/result/'+first.meeting_id,headers={'Authorization':'Bearer wrong'}).status_code==403
    assert ingress.get('/ready',headers={'Authorization':''}).status_code==403


def test_lost_reply_restart_exact_replay_no_second_import(ingress,tmp_path):
    class Lost:
        def get(self,*a,**k):return ingress.get(*a,**k)
        def post(self,*a,**k):
            r=ingress.post(*a,**k);assert r.status_code==200
            raise httpx.ReadTimeout('synthetic')
    b=bridge(tmp_path,Lost())
    with pytest.raises(Rejected,match='submission_uncertain'):b.submit(GOOD,'synthetic1','.wav',wav())
    b=bridge(tmp_path,ingress);b.submit(GOOD,'synthetic1','.wav',wav())
    with pytest.raises(Rejected,match='payload_conflict'):b.submit(GOOD,'synthetic1','.wav',b'changed')
    with Session() as s:assert s.scalar(select(func.count()).select_from(Meeting))==1


def test_stt_failure_terminal_without_partial_report(ingress,tmp_path):
    b=bridge(tmp_path,ingress);receipt=b.submit(GOOD,'synthetic1','.wav',wav())
    from app.worker import process_one
    from app.ai import ProcessingError
    def fail(path):raise ProcessingError('synthetic_decode_failed')
    assert process_one(transcriber=fail)
    assert b.result(GOOD,'synthetic1').status=='failed'
    assert b.result(GOOD,'synthetic1').content is None
    assert b.submit(GOOD,'synthetic2','.wav',wav()).status=='accepted'


def test_gateway_entry_uses_real_queue_and_denies_other_bot_user_group(ingress,tmp_path):
    b=bridge(tmp_path,ingress);sent=[]
    # Gateway authenticates verified Telegram transport, not caller-provided principal.
    b.authenticate=lambda u:__import__('app.recap_bridge.gateway',fromlist=['principal']).principal(u,'101')
    update={'message':{'from':{'id':101},'chat':{'id':101,'type':'private'},'document':{'file_id':'fixture','file_unique_id':'synthetic1','file_name':'synthetic.wav','file_size':len(wav())}}}
    handle(update,'101',b,lambda *a:sent.append(a),lambda fid:wav())
    handle(update,'101',b,lambda *a:sent.append(a),lambda fid:wav())
    with Session() as s:assert s.scalar(select(func.count()).select_from(Meeting))==1
    for bad in (Principal('minutes','101',True,True),Principal('recap','202',True,True),Principal('recap','101',False,True)):
        b.authenticate=lambda p:p
        with pytest.raises(Rejected,match='not_allowed'):b.result(bad,'synthetic1')
    assert len(sent)==2
