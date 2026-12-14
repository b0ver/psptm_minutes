"""Concrete scoped transport for the existing offline bridge's durable protocol."""
from uuid import UUID

from app.telegram_reports import report_names
from .core import Bridge,Receipt,Report,Rejected,PROCESSING


class MinutesPort:
    def __init__(self,client):self.client=client;self.keys={}
    def ready(self):
        r=self.client.get('/ready');r.raise_for_status()
        return r.json()=={'queue':'minutes','workers':'existing_minutes_workers','scope':'recap_only'}
    def upload(self,request):
        key=self.keys[request.import_session]
        r=self.client.post('/submit/'+key,content=request.recording,headers={'X-Recording-Suffix':request.suffix})
        r.raise_for_status();v=r.json();return Receipt(v['meeting_id'],v['status'])
    def report(self,mid,report_type):
        if report_type!='tldr' and report_type not in report_names():raise Rejected('report_type_denied')
        r=self.client.get('/result/'+mid,params={'report_type':report_type});r.raise_for_status();v=r.json()
        return Report(v['status'],v.get('content'))

    def receipt(self, import_id):
        response = self.client.get('/receipt/' + str(UUID(import_id)))
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return str(UUID(response.json()['meeting_id']))

    def duplicate(self, digest):
        response = self.client.get('/duplicate', headers={'X-Recording-SHA256': digest})
        response.raise_for_status()
        sid = response.json()['import_id']
        return None if sid is None else str(UUID(sid))

    def request(self, mid, report_type):
        if report_type not in report_names():
            raise Rejected('report_type_denied')
        response = self.client.post('/reports/' + str(UUID(mid)) + '/' + report_type)
        response.raise_for_status()
        status = response.json()['status']
        if status not in PROCESSING:
            raise Rejected('report_unavailable')
        return status


class QueuedBridge(Bridge):
    """Queue-only admission replaces the prototype's unimplemented GPU-idle gate.

    No compute/reservation happens here. Actual work is claimed exclusively by
    existing Minutes workers and their existing locks. No live-priority promise.
    """
    def _admit(self):
        try:ready=self.backend.ready()
        except Exception:ready=False
        if ready is not True:raise Rejected('shared_queue_unavailable')
    def submit(self,assertion,media_key,suffix,data, *, on_register=None):
        sid = self._uuid(media_key)
        self.backend.keys[sid] = media_key
        try:
            return super().submit(assertion,media_key,suffix,data,on_register=on_register)
        finally:
            self.backend.keys.pop(sid, None)
