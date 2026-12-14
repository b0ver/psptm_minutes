"""Private ReCap-only ingress. Uses the existing Minutes upload and shared workers.

Run as a separate service; never mount this router on the ordinary API.
"""
from io import BytesIO
import hmac
import json
import os
import re
from uuid import UUID,uuid5

from fastapi import FastAPI,Request,HTTPException,UploadFile
from sqlalchemy import select,text
from app import reports
from app.api import upload,lifespan
from app.db import Session,RecapImport,RecordingImport,Meeting,MeetingReport
from app.settings import secret
from app.recap_bridge.core import MAX_BYTES,MEDIA,TOKEN_ID
from app.telegram_reports import report_names

app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)


def identity(request):
    try:
        key=secret('RECAP_BRIDGE_KEY');owner=os.environ['RECAP_OWNER']
        namespace=UUID(os.environ['RECAP_NAMESPACE'])
    except (RuntimeError,KeyError,ValueError):raise HTTPException(503,'recap_unconfigured') from None
    if len(key)<32 or not owner.isdigit():raise HTTPException(503,'recap_unconfigured')
    if not hmac.compare_digest(request.headers.get('authorization',''),'Bearer '+key):
        raise HTTPException(403,'recap_access_denied')
    if (request.headers.get('x-recap-owner', owner) != owner or
            request.headers.get('x-recap-namespace', str(namespace)) != str(namespace)):
        raise HTTPException(403,'recap_binding_conflict')
    return owner,namespace


@app.get('/ready')
def ready(request:Request):
    identity(request)
    with Session() as s:s.execute(text('SELECT 1 FROM recap_imports LIMIT 1'))
    return {'queue':'minutes','workers':'existing_minutes_workers','scope':'recap_only'}


@app.post('/submit/{media_key}')
async def submit(media_key:str,request:Request):
    owner,namespace=identity(request)  # Authenticate before reading any body.
    suffix=request.headers.get('x-recording-suffix','')
    if not TOKEN_ID.fullmatch(media_key) or suffix not in MEDIA:raise HTTPException(422,'invalid_media')
    data=bytearray()
    async for chunk in request.stream():
        if len(data)+len(chunk)>MAX_BYTES:raise HTTPException(413,'recap_media_too_large')
        data.extend(chunk)
    if not data:raise HTTPException(422,'invalid_media')
    sid=str(uuid5(namespace,json.dumps(['recap',owner,media_key])))
    result=await upload(title='ReCap: uploaded recording',recording=UploadFile(filename='recap'+suffix,file=BytesIO(data)),
        analysis_types='["tldr"]',meeting_date='',participants='',import_session=sid,recording_complete=True,telemost_context='')
    with Session.begin() as s:
        # Receipt is the authority, including a lost reply before binding commit.
        s.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key,0))'),{'key':'recap:'+sid})
        receipt=s.get(RecordingImport,sid);assert receipt
        prior=s.get(RecapImport,sid)
        if prior and prior.owner!=owner:raise HTTPException(409,'recap_binding_conflict')
        if not prior:s.add(RecapImport(session_id=sid,meeting_id=receipt.meeting_id,owner=owner))
        meeting=s.get(Meeting,receipt.meeting_id)
        return {'meeting_id':meeting.id,'status':meeting.status}


def owned_meeting(s, owner, mid, *, lock=False):
    try:
        mid = str(UUID(mid))
    except ValueError:
        raise HTTPException(404, 'recap_unknown_upload') from None
    query = select(Meeting).join(RecapImport, RecapImport.meeting_id == Meeting.id).where(
        Meeting.id == mid, RecapImport.owner == owner)
    meeting = s.scalar(query.with_for_update() if lock else query)
    if not meeting:
        raise HTTPException(404, 'recap_unknown_upload')
    return meeting


def section(s, mid, name):
    return s.scalar(select(MeetingReport).where(
        MeetingReport.meeting_id == mid, MeetingReport.template_id == name))


@app.get('/receipt/{import_id}')
def receipt(import_id: str, request: Request):
    """Reconcile a lost acknowledgement without resubmitting any media."""
    owner, _ = identity(request)
    with Session() as s:
        mid = s.scalar(select(RecapImport.meeting_id).where(
            RecapImport.session_id == import_id, RecapImport.owner == owner))
        if not mid:
            raise HTTPException(404, 'recap_unknown_upload')
        return {'meeting_id': mid}


@app.get('/duplicate')
def duplicate(request: Request):
    """Only legacy fingerprints need a content match via the authoritative receipt."""
    owner, _ = identity(request)
    digest = request.headers.get('x-recording-sha256', '')
    if not re.fullmatch('[a-f0-9]{64}', digest):
        raise HTTPException(422, 'invalid_digest')
    with Session() as s:
        sid = s.scalar(select(RecapImport.session_id).join(
            RecordingImport, RecordingImport.session_id == RecapImport.session_id).where(
                RecapImport.owner == owner, RecordingImport.recording_sha256 == digest
            ).order_by(RecordingImport.created_at.desc()).limit(1))
        return {'import_id': sid}


@app.post('/reports/{meeting_id}/{report_type}')
def request_report(meeting_id: str, report_type: str, request: Request):
    owner, _ = identity(request)
    if report_type not in report_names():
        raise HTTPException(422, 'report_type_denied')
    with Session.begin() as s:
        m = owned_meeting(s, owner, meeting_id, lock=True)
        summary = section(s, m.id, 'tldr')
        if (m.status != 'ready' or not m.transcript or not summary or summary.status != 'ready'
                or not (summary.content or '').strip()):
            raise HTTPException(409, 'summary_not_ready')
        # A stale/repeated button must never restart an existing failed section.
        report = section(s, m.id, report_type)
        if not report:
            reports.enqueue(s, m, [report_type])
        return {'status': report.status if report else 'queued'}


@app.get('/result/{meeting_id}')
def result(meeting_id:str,request:Request, report_type:str='tldr'):
    owner,_=identity(request)
    if report_type != 'tldr' and report_type not in report_names():
        raise HTTPException(422,'report_type_denied')
    with Session() as s:
        m=owned_meeting(s,owner,meeting_id)
        if m.status=='failed':return {'status':'failed'}
        report=section(s,m.id,report_type)
        if not report:raise HTTPException(404,'recap_unknown_report')
        if report and report.status=='ready' and report.content and report.content.strip():
            return {'status':'ready','content':report.content}
        if report and report.status=='failed':return {'status':'failed'}
        return {'status':'processing' if m.status in {'processing','ready'} else 'queued'}
