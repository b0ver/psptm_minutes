"""Two explicitly enrolled private operators share one durable session decision."""
from datetime import datetime, timedelta, timezone
import math
import os
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from app.db import Session, RecordingSupervision, TelegramUser, TelegramCommand, now

TERMINAL={'uploaded','failed','cancelled','partial_saved','upload_uncertain','import_rejected'}
FIRST_SECONDS=90*60
FRESH_SECONDS=15
CONFIRM_SECONDS=120


def operators():
    users={x.strip() for x in os.getenv('MINUTES_RECORDING_OPERATORS','').split(',') if x.strip()}
    return users if len(users)==2 and all(x.isdigit() for x in users) else set()


def extension_seconds():
    try:value=int(os.getenv('MINUTES_RECORDING_EXTENSION_MINUTES','90'))
    except ValueError:return 90*60
    return value*60 if 5<=value<=240 else 90*60


def private_operator(s,user):
    u=s.get(TelegramUser,user)
    return user in operators() and u and u.active and u.chat_id==user


def stop_requested(sid):
    """The owner and both operators control the same recording."""
    return select(TelegramCommand.id).where(
        TelegramCommand.kind.in_(['stop','operator_stop']),
        TelegramCommand.body['session_id'].as_string()==sid,
        TelegramCommand.status.in_(['pending','done']),
    ).exists()


def recording_label(row):
    started=row.started_at.astimezone(ZoneInfo('Europe/Moscow'))
    return f'№{row.session_id[:8]} · {started:%H:%M} МСК'


def watch(client):
    if not operators():return
    from app.telegram_ui import API, emit, keyboard, button
    try:
        response=client.get(API+'/api/telemost/sessions');response.raise_for_status()
        states=response.json()
        if not isinstance(states,list):return
    except (httpx.RequestError,httpx.HTTPStatusError,ValueError):return
    at=now()
    for state in states:
        try:
            sid=str(UUID(state['id']));value=state.get('recording_started_at')
            if type(value) not in (float,int) or not math.isfinite(value) or value>at.timestamp():continue
            started=datetime.fromtimestamp(value,timezone.utc)
            status=state['status']
            if status not in TERMINAL|{'recording','stopping','finishing','saved','uploading'}:continue
        except (TypeError,ValueError,KeyError,OverflowError,OSError):continue
        with Session.begin() as s:
            s.execute(insert(RecordingSupervision).values(session_id=sid,started_at=started,
                due_at=started+timedelta(seconds=FIRST_SECONDS),observed_at=at,
                observed_status=status,generation=0,decision='open').on_conflict_do_nothing())
            row=s.scalar(select(RecordingSupervision).where(RecordingSupervision.session_id==sid).with_for_update())
            if row.started_at!=started:continue  # A reused identity is not a new authority.
            row.observed_at=at;row.observed_status=status
            if row.decision=='stop' and status in TERMINAL:
                outcome={'uploaded':'Файл принят приложением. Обработка идёт отдельно.',
                         'partial_saved':'Сохранена неполная запись; нужен явный импорт.',
                         'upload_uncertain':'Файл сохранён; результат импорта пока неизвестен.',
                         'failed':'Завершение с ошибкой. Проверьте сохранённый файл и импорт.',
                         'cancelled':'Запись отменена.'}.get(status,'Проверьте результат импорта.')
                if state.get('error_code')=='recording_import_rejected':outcome='Запись сохранена, но импорт отклонён. Нужна проверка и повтор той же записи.'
                for user in sorted(operators()):
                    if private_operator(s,user):emit(s,user,f'duration-final:{sid}:{user}',outcome)
            if status!='recording' or row.decision!='open' or at<=row.due_at:continue
            if s.scalar(select(stop_requested(sid))):continue
            for user in sorted(operators()):
                if not private_operator(s,user):continue
                emit(s,user,f'duration:{sid}:{row.generation}:{user}',
                    'Запись '+recording_label(row)+' идет больше 90 минут. Без ответа запись продолжится. '
                    'После двух часов расшифровка может быть недоступна.',
                    keyboard([[button(f'Напомнить через {extension_seconds()//60} мин',f'v1:dur_extend:{sid}:{row.generation}')],
                              [button('Завершить…',f'v1:dur_stop:{sid}:{row.generation}')]]))


def callback(s,user,op,parts,update_id,reply):
    from app.telegram_ui import button,keyboard,emit,dialog,set_dialog
    if not private_operator(s,user):raise ValueError('access')
    at=now()
    if op=='ops' and parts==['v1','ops']:
        rows=s.scalars(select(RecordingSupervision).where(RecordingSupervision.observed_status=='recording',
            RecordingSupervision.observed_at.between(at-timedelta(seconds=FRESH_SECONDS),at),
            RecordingSupervision.decision=='open',~stop_requested(RecordingSupervision.session_id)))
        buttons=[[button('Завершить '+recording_label(r)+'…',f'v1:ops_stop:{r.session_id}:{r.generation}')]
                 for r in rows]
        reply('Выберите запись для завершения.' if buttons else 'Нет подтверждённых активных записей.',keyboard(buttons));return
    if op=='ops_yes' and len(parts)==3 and parts[:2]==['v2','ops_yes']:
        d=dialog(s,user)
        if not d or d.step!='ops_stop' or d.revision!=parts[2]:raise ValueError('expired')
        # Consume this prompt even if the latest observation no longer allows a stop.
        s.delete(d)
        sid=d.data['session_id'];generation=d.data['generation'];source=d.data['source']
        if source not in {'ops_stop','dur_stop'}:raise ValueError('command')
    elif op in {'ops_stop','dur_stop','dur_extend'} and len(parts)==4 and parts[:2]==['v1',op]:
        sid=str(UUID(parts[2]));generation=int(parts[3]);source=op
    else:
        # v1:ops_confirm had no expiring, user-bound confirmation.
        raise ValueError('command')
    row=s.scalar(select(RecordingSupervision).where(RecordingSupervision.session_id==sid).with_for_update())
    at=now()
    if (not row or row.generation!=generation or row.decision!='open' or row.observed_status!='recording'
        or not at-timedelta(seconds=FRESH_SECONDS)<=row.observed_at<=at
        or s.scalar(select(stop_requested(sid)))):
        raise ValueError('stale')
    if source.startswith('dur_') and at<=row.due_at:raise ValueError('not_due')
    if op in {'ops_stop','dur_stop'}:
        d=set_dialog(s,user,'ops_stop',{'session_id':sid,'generation':generation,
                                        'started_at':row.started_at.isoformat(),'source':op})
        d.expires_at=at+timedelta(seconds=CONFIRM_SECONDS)
        reply('Завершить запись '+recording_label(row)+'?\n'
              'Ассистент выйдет из этой встречи и попробует сохранить звук. Другие встречи продолжатся.',
              keyboard([[button('Завершить только №'+sid[:8],f'v2:ops_yes:{d.revision}')],
                        [button('Отмена','v1:cancel')]]));return
    if op=='dur_extend':
        row.due_at=at+timedelta(seconds=extension_seconds());row.generation+=1
        text='Запись продолжается. Следующее напоминание через '+str(extension_seconds()//60)+' мин.'
    else:
        if at>=d.expires_at or d.data['started_at']!=row.started_at.isoformat():raise ValueError('stale')
        row.decision='stop';row.command_id=str(uuid4())
        s.add(TelegramCommand(id=row.command_id,update_id=update_id,user_id=user,kind='operator_stop',
                             body={'session_id':sid}))
        text='Запрошено штатное завершение выбранной записи. Сохранение ещё не подтверждено.'
    for actor in sorted(operators()):
        if private_operator(s,actor):emit(s,actor,f'duration-decision:{sid}:{generation}:{actor}',recording_label(row)+'\n'+text)


def dispatch_stop(s,cmd,client):
    from app.telegram_ui import API,command_retry
    row=s.scalar(select(RecordingSupervision).where(RecordingSupervision.session_id==cmd.body.get('session_id')).with_for_update())
    if not private_operator(s,cmd.user_id) or not row or row.command_id!=cmd.id or row.decision!='stop':
        cmd.status='failed';return True
    cmd.attempts+=1
    try:
        response=client.get(API+'/api/telemost/sessions/'+row.session_id);response.raise_for_status()
        state=response.json()
        if not isinstance(state,dict) or state.get('id')!=row.session_id:raise ValueError('identity')
        if state.get('status') in TERMINAL|{'stopping','finishing','saved','uploading'}:
            cmd.status='done';return True
        if state.get('status')!='recording':raise ValueError('state')
        started=state.get('recording_started_at')
        if (type(started) not in (int,float) or not math.isfinite(started)
                or datetime.fromtimestamp(started,timezone.utc)!=row.started_at):
            raise ValueError('identity')
        response=client.post(API+'/api/telemost/sessions/'+row.session_id+'/stop',json={})
        response.raise_for_status();state=response.json()
        if not isinstance(state,dict) or state.get('id')!=row.session_id or state.get('status') not in TERMINAL|{'stopping','finishing','saved','uploading'}:
            raise ValueError('unconfirmed')
        cmd.status='done'
    except (httpx.RequestError,httpx.HTTPStatusError,ValueError,KeyError,OverflowError,OSError,TypeError):command_retry(s,cmd)
    return True
