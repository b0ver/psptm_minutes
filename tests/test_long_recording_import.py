import asyncio,hashlib,json,wave
from uuid import uuid4
import httpx
import pytest
from app.ai import ProcessingError
from app.media import decode_local
from app.meeting_context import Context
from integrations.telemost import service

@pytest.mark.parametrize('duration',[19858.322,73795.309])
def test_long_context_import_has_no_8000_second_cutoff(client,duration):
    sid=str(uuid4());context={'turns':[{'start':0,'end':duration,'names':[]}]}
    assert Context.model_validate(context).turns[0].end==duration
    body={'title':'Synthetic long context','import_session':sid,'telemost_context':json.dumps(context)}
    r=client.post('/api/meetings',data=body,files={'recording':('test.wav',b'synthetic')});assert r.status_code==201
    again=client.post('/api/meetings',data=body,files={'recording':('test.wav',b'synthetic')})
    assert again.status_code==200 and again.json()['id']==r.json()['id']


def test_real_synthetic_pcm_two_hour_decoder_limit_is_explicit(tmp_path):
    path=tmp_path/'long.wav'
    with wave.open(str(path),'wb') as w:
        w.setparams((1,2,16000,0,'NONE','none'))
        for _ in range(7201):w.writeframesraw(bytes(32000))
    with pytest.raises(ProcessingError) as caught:decode_local(path)
    assert caught.value.code=='recording_exceeds_two_hours'
    assert path.stat().st_size>7200*32000  # Original retained, never silently truncated.


def test_rejected_import_retains_manifest_and_exact_key_retry(monkeypatch,tmp_path):
    sid=str(uuid4());folder=tmp_path/sid;folder.mkdir();file=folder/'recording.webm';file.write_bytes(b'synthetic')
    monkeypatch.setattr(service,'DATA',tmp_path)
    monkeypatch.setattr(service,'sessions',{sid:{'id':sid,'title':'Synthetic','analysis_types':['tldr'],'status':'saved'}})
    calls=[];reject=[True]
    def request(r):
        calls.append((r.method,r.url.path))
        if r.method=='GET':return httpx.Response(404)
        return httpx.Response(422,json={'detail':'untrusted'}) if reject[0] else httpx.Response(201,json={'id':str(uuid4())})
    original=httpx.AsyncClient
    monkeypatch.setattr(httpx,'AsyncClient',lambda **kwargs:original(transport=httpx.MockTransport(request),**kwargs))
    asyncio.run(service.import_recording(sid,file))
    assert service.sessions[sid]['status']=='failed' and service.sessions[sid]['retryable'] is True
    assert service.sessions[sid]['import_http_status']==422
    manifest=json.loads((folder/'import-manifest.json').read_text())
    assert manifest['recording_sha256']==hashlib.sha256(b'synthetic').hexdigest()
    assert file.read_bytes()==b'synthetic'
    reject[0]=False;asyncio.run(service.import_recording(sid,file))
    assert service.sessions[sid]['status']=='uploaded'
    assert json.loads((folder/'import-manifest.json').read_text())==manifest
    assert [p for m,p in calls if m=='GET']==['/api/recording-imports/'+sid]*2
