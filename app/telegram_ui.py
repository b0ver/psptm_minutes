"""Telegram control interface. Private chats; every resource operation is owner scoped.
A confirmed recording includes private delivery of its draft summary. Files require a request.
"""
from datetime import timedelta
import hashlib
import json
import math
import os
import re
from uuid import uuid4, UUID

import httpx
from sqlalchemy import select, and_, exists, cast, Date, DateTime, func, literal

from app import reports, telegram_results
from app.telegram_live import home, card_view, live_callback
from app.recorder_pool import size
from app.db import (Session, Meeting, Action, Outbox, TelegramUser, TelegramResource,
                    TelegramDialog, TelegramEvent, TelegramCommand, TelegramCard, RecordingImport, RecapImport, now)
from app.registry import locked_action, change_status

API = os.getenv('MINUTES_API_URL', 'http://api:8080').rstrip('/')
TERMINAL = {'uploaded', 'failed', 'cancelled', 'partial_saved', 'upload_uncertain'}
SESSION_LABELS = {'starting':'Запуск', 'opening':'Открываем Телемост', 'preparing':'Готовим вход',
    'waiting_host':'Ожидаем допуска — впустите «Ассистента протокола · запись»', 'joined':'Ассистент вошёл',
    'recording':'Идёт запись', 'stopping':'Останавливаем запись', 'finishing':'Сохраняем запись',
    'saved':'Файл сохранён', 'uploading':'Передаём на обработку', 'uploaded':'Файл принят приложением',
    'partial_saved':'Сохранена часть записи', 'upload_uncertain':'Запись сохранена. Подтверждения импорта пока нет.',
    'failed':'Ошибка подключения или записи', 'cancelled':'Отменено'}
MEETING_LABELS={'queued':'В очереди на транскрибацию', 'processing':'Транскрибация', 'ready':'Транскрипт готов', 'failed':'Ошибка транскрибации'}
REPORT_LABELS={'queued':'в очереди','processing':'готовится','ready':'готов','failed':'ошибка'}
STOP_CONFIRMED = TERMINAL | {'stopping', 'finishing', 'saved', 'uploading'}


def session_summary(state):
    """Metadata only. Never present a cached status as a live observation."""
    status = SESSION_LABELS.get(state.get('status'), 'Состояние неизвестно')
    issue = state.get('_agent_issue')
    uncertain = state.get('_stop_uncertain')
    lines = [state.get('title') or 'Название встречи неизвестно']
    if uncertain:
        lines.append('Результат остановки не подтвержден.')
    if issue == 'unavailable':
        lines.append('Связь с агентом потеряна. Текущее состояние записи неизвестно.')
    elif issue:
        lines.append('Состояние сессии не подтверждено. Сохранение записи неизвестно.')
    lines.append('Последнее известное состояние: ' + status if issue or uncertain else status)
    confirmed = state.get('_agent_confirmed_at')
    valid_time = lambda value: type(value) in (int, float) and math.isfinite(value)
    if issue or uncertain:
        lines.append(f'Последнее подтверждение: {max(0, int((now().timestamp()-confirmed)/60))} мин. назад.'
                     if valid_time(confirmed) else 'Время последнего подтверждения неизвестно.')
    origin = state.get('recording_started_at') if state.get('status') == 'recording' else state.get('created_at')
    measured = confirmed if issue or uncertain else now().timestamp()
    if valid_time(origin) and valid_time(measured):
        label = 'Последняя известная длительность' if issue or uncertain else ('Длительность' if state.get('status') == 'recording' else 'Возраст сессии')
        lines.append(f'{label}: {max(0, int((measured-origin)/60))} мин.')
    return lines


def confirmed_snapshot(state, prior=None):
    if not isinstance(state, dict) or state.get('status') not in SESSION_LABELS:
        raise ValueError('unexpected_session_state')
    result = {k: v for k, v in state.items() if not k.startswith('_')}
    result['_agent_confirmed_at'] = now().timestamp()
    if (prior or {}).get('_stop_uncertain') and state['status'] not in STOP_CONFIRMED:
        result['_stop_uncertain'] = True
    return result


def uncertain_stop(s, sid, issue):
    card = s.get(TelegramCard, sid)
    if card:
        card.snapshot = {'id': sid, 'status': 'starting', **(card.snapshot or {}),
                         '_stop_uncertain': True, '_agent_issue': issue}
        card.settled = False


def button(text, data):
    assert len(data.encode()) <= 64
    return {'text':text, 'callback_data':data}


def keyboard(rows):
    return {'inline_keyboard':rows}


def menu(user=None):
    rows=[[button('Мои встречи','v1:meetings:0'),button('К записям','v2:live')],
        [button('Мои поручения','v1:tasks:open:0')], [button('Подключить к Телемосту','v2:liveconnect')],
        [button('Помощь','v1:help')]]
    from app.recording_supervision import operators
    if user in operators():rows.append([button('Управление записями','v1:ops')])
    from app.recovery_control import enabled
    if user is not None and enabled(user):
        rows.append([button('Перезагрузить','v1:repair')])
    return keyboard(rows)


def owned(s, user, kind, rid):
    resource = s.get(TelegramResource, (kind, rid))
    if not resource or resource.user_id != user:
        return False
    if kind == 'session':
        from app.recovery_control import owns
        return owns(s, user, rid)
    if kind == 'meeting':
        if s.scalar(select(RecapImport.session_id).where(RecapImport.meeting_id == rid)):
            return False
        receipt = s.scalar(select(RecordingImport).where(RecordingImport.meeting_id == rid))
        if receipt and s.get(TelegramResource, ('session', receipt.session_id)):
            return owned(s, user, 'session', receipt.session_id)
    return True


def dialog(s, user):
    d=s.get(TelegramDialog,user)
    if d and d.expires_at <= now():
        s.delete(d);s.flush();return None
    return d


def existing_recording(s, user, url):
    """Reuse only an owned unresolved attempt for this exact validated link.

    Cached active/uncertain state prevents a duplicate; it never proves idle.
    Calendar ownership must already be established by the existing contract.
    """
    from app.db import CalendarOccurrence
    query=(select(TelegramCard, TelegramCommand)
        .join(TelegramResource, and_(TelegramResource.kind=='session',
              TelegramResource.resource_id==TelegramCard.session_id))
        .outerjoin(TelegramCommand, TelegramCommand.id==TelegramCard.session_id)
        .outerjoin(CalendarOccurrence, CalendarOccurrence.session_id==TelegramCard.session_id)
        .where(TelegramResource.user_id==user, TelegramCard.user_id==user,
               (TelegramCommand.body['url'].as_string()==url) | (CalendarOccurrence.start_request['url'].as_string()==url))
        .order_by(TelegramResource.created_at.desc()))
    for card, command in s.execute(query):
        state=card.snapshot or {}
        if ((command and command.kind=='start' and command.status=='pending') or
            (state.get('status') in SESSION_LABELS and state['status'] not in TERMINAL) or
            state.get('error_code')=='start_result_unknown' or
            state.get('_agent_issue') or state.get('_stop_uncertain')):
            card.settled=False
            return card
    return None


def start_rejection(response):
    """Allowlisted legacy recorder contract; arbitrary 409 is not busy."""
    try:
        detail=response.json().get('detail')
    except (ValueError, AttributeError):
        detail=None
    if response.status_code==409:
        if detail=='Встреча уже записывается или ожидает подтверждения':
            return 'room_in_use'
        if detail in ('Агент уже занят встречей. Сначала завершите её.', 'Агент уже занят встречей'):
            return 'agent_busy'
        if detail=='Ключ запуска использован с другими параметрами':
            return 'start_key_conflict'
        return 'start_conflict'
    return 'start_rejected'


def set_dialog(s, user, step, data):
    d=s.get(TelegramDialog,user)
    if not d:
        d=TelegramDialog(user_id=user);s.add(d)
    d.step,d.data,d.revision,d.expires_at=step,data,str(uuid4()),now()+timedelta(minutes=15)
    return d


def emit(s, user, key, text, markup=None, message_id=None, card=None, fingerprint=None, stage=None):
    if s.scalar(select(TelegramEvent.id).where(TelegramEvent.event_key==key)):
        return
    u=s.get(TelegramUser,user)
    payload={'chat_id':u.chat_id,'text':text[:4000]}
    if markup is not None:payload['reply_markup']=markup
    if message_id:payload['message_id']=message_id
    s.add(TelegramEvent(event_key=key,user_id=user,payload=payload,
        method='editMessageText' if message_id else 'sendMessage',card_id=card,card_fingerprint=fingerprint,card_stage=stage))


def meeting_scope(user):
    return telegram_results.live_meeting(Meeting.id) & exists().where(TelegramResource.kind=='meeting',TelegramResource.resource_id==Meeting.id,TelegramResource.user_id==user)


def action_scope(user):
    return telegram_results.live_meeting(Action.meeting_id) & exists().where(TelegramResource.kind=='meeting',TelegramResource.resource_id==Action.meeting_id,TelegramResource.user_id==user)


def meetings_view(s,user,page=0):
    items=list(s.scalars(select(Meeting).where(meeting_scope(user)).order_by(Meeting.created_at.desc(),Meeting.id).offset(page*5).limit(6)))
    rows=[[button(m.title[:50],f'v1:m:{m.id}')] for m in items[:5] if owned(s,user,'meeting',m.id)]
    navigation=[]
    if page:navigation.append(button('Назад',f'v1:meetings:{page-1}'))
    if len(items)>5:navigation.append(button('Далее',f'v1:meetings:{page+1}'))
    if navigation:rows.append(navigation)
    rows.append([button('Главное меню','v1:menu')])
    return ('Мои встречи' if items else 'У вас пока нет обработанных встреч. Отправьте ссылку Телемоста, чтобы начать.'),keyboard(rows)


def meeting_view(s,user,rid):
    if not owned(s,user,'meeting',rid):return 'Встреча недоступна.',menu()
    m=s.get(Meeting,rid)
    if not m:return 'Встреча недоступна.',menu()
    analysis=reports.state(s,rid)
    lines=[m.title,MEETING_LABELS.get(m.status,'Обработка'),'', 'Отчеты · Черновики']
    lines += [f"• {r['name']}: {REPORT_LABELS.get(r['status'],'ожидание')}" for r in analysis['reports']]
    lines.append('\nМожно скачать отдельные файлы в этот чат.')
    from app.db import RecordingImport
    receipt=s.scalar(select(RecordingImport).where(RecordingImport.meeting_id==rid))
    if receipt and not receipt.complete:lines.insert(2,'Неполная запись: выводы относятся только к сохранённой части.')
    rows=[]
    if any(r['id']=='tldr' and r['status']=='ready' and (r['content'] or '').strip() for r in analysis['reports']):
        rows.append([button('Открыть краткий итог',f'v2:brief:{rid}')])
    if m.transcript and telegram_results.choices_open(s,user,rid):
        rows.append([button('Выбрать отчет',f'v2:options:{rid}')])
    rows.extend([[button('Скачать Markdown',f'v1:files:{rid}')],
        [button('Обновить',f'v1:m:{rid}'),button('Мои встречи','v1:meetings:0')]])
    return '\n'.join(lines),keyboard(rows)


def tasks_view(s,user,mode,page):
    query=select(Action).where(action_scope(user),Action.status.in_(['approved','in_progress','done']))
    if mode=='open':query=query.where(Action.status.in_(['approved','in_progress']))
    elif mode=='overdue':query=query.where(Action.status!='done',Action.due_on < cast(func.timezone(Action.timezone,literal(now(),type_=DateTime(timezone=True))),Date))
    elif mode=='without_due':query=query.where(Action.status!='done',Action.due_on.is_(None))
    elif mode=='done':query=query.where(Action.status=='done')
    else:return 'Неизвестный фильтр.',menu()
    items=list(s.scalars(query.order_by(Action.id).offset(page*4).limit(5)))
    lines=['Мои утвержденные поручения']
    statuses={'approved':'утверждено','in_progress':'в работе','done':'выполнено'}
    rows=[]
    for i,a in enumerate(items[:4],1):
        if not owned(s,user,'meeting',a.meeting_id):continue
        lines += [f'\n{i}. {a.text[:450]}',f"Ответственный: {a.owner or 'не указан'} · Срок: {a.due_on or 'не указан'} ({a.timezone})",f"Статус: {statuses[a.status]}"]
        if a.status!='done':rows.append([button(f'{i}: В работе',f'p:{a.id}:{a.version}'),button(f'{i}: Выполнено',f'd:{a.id}:{a.version}')])
    if not items:lines.append('Поручений по этому фильтру нет. Черновики утверждаются в локальном приложении.')
    nav=[]
    if page:nav.append(button('Назад',f'v1:tasks:{mode}:{page-1}'))
    if len(items)>4:nav.append(button('Далее',f'v1:tasks:{mode}:{page+1}'))
    if nav:rows.append(nav)
    rows += [[button('Открытые','v1:tasks:open:0'),button('Выполненные','v1:tasks:done:0')],
        [button('Просроченные','v1:tasks:overdue:0'),button('Без срока','v1:tasks:without_due:0')],
        [button('Главное меню','v1:menu')]]
    return '\n'.join(lines),keyboard(rows)


def recording_form(d):
    data=d.data
    text=(f"СветЛановна · Телемост\n{data['title']}\nОжидаемая длительность · {data['duration_minutes']} мин.\n\n"
          'Ассистент войдет с выключенными камерой и микрофоном. Понадобится допуск. '
          'Длительность не останавливает запись.\n\n'
          'Пришлю краткий итог в этот личный чат. Затем предложу отчеты. '
          'Поручения утверждает человек.\n\n'
          'Организатор и участники разрешили запись?')
    return text,keyboard([[button('Да, подключить',f'v2:launch:{d.revision}')],
        [button('Название',f'v2:title:{d.revision}'),button('Длительность',f'v2:duration:{d.revision}')],
        [button('Отмена','v1:cancel')]])


def handle(s,update,allow_all,allowed_users):
    callback=update.get('callback_query');message=callback.get('message') if callback else update.get('message')
    source=(callback or message or {}).get('from',{})
    if not message or source.get('is_bot'):return None
    chat=message.get('chat',{});user=str(source.get('id',''))
    if not user.isdigit() or chat.get('type')!='private' or str(chat.get('id'))!=user:
        return (callback['id'],'Используйте личный чат с ботом.') if callback else None
    if not allow_all and user not in allowed_users:
        return (callback['id'],'Нет доступа') if callback else None
    u=s.scalar(select(TelegramUser).where(TelegramUser.user_id==user).with_for_update(key_share=True))
    if not u:u=TelegramUser(user_id=user,chat_id=str(chat['id']),active=True);s.add(u);s.flush()
    if u.chat_id!=str(chat['id']):return (callback['id'],'Недоступный чат') if callback else None
    u.active=True
    key='update:'+str(update['update_id']);d=dialog(s,user)
    def reply(text,markup=None):
        emit(s,user,key,text,markup, message.get('message_id') if callback else None)
    def reset():
        if d:s.delete(d);s.flush()
    if not callback:
        text=(message.get('text') or '').strip()
        command=text.split()[0].split('@')[0] if text else ''
        if command in {'/start','/menu','/cancel'}:
            reset();reply(*home(s,user));return None
        if command=='/meetings':reply(*meetings_view(s,user));return None
        if command=='/tasks':reply(*tasks_view(s,user,'open',0));return None
        if command=='/status':reply(*home(s,user));return None
        if command in {'/telemost','/new'}:
            live_callback(s,user,['v2','liveconnect'],reply);return None
        if command=='/help':reply(help_text(),menu(user));return None
        if message.get('document') or message.get('audio') or message.get('voice') or message.get('video'):
            reply('Для аудиофайлов откройте Recap. СветЛановна принимает ссылки Телемоста.',menu(user));return None
        if d and d.step=='title' and d.data.get('ui')==2:
            if not text or len(text)>200:reply('Введите название длиной от 1 до 200 символов.');return None
            d=set_dialog(s,user,'record',{**d.data,'title':text,'title_from_telemost':False});reply(*recording_form(d));return None
        if re.fullmatch(r'https://telemost\.yandex\.(ru|com)/j/[A-Za-z0-9_-]{8,128}',text):
            prior=existing_recording(s,user,text)
            if prior:
                reset()
                if not owned(s,user,'session',prior.session_id):reply('Запуск не повторяю. Владелец записи требует проверки.',menu(user))
                else:reply(*card_view(s,user,prior.snapshot or {'id':prior.session_id,'status':'starting'}))
                return None
            d=set_dialog(s,user,'record',{'url':text,'title':'Название из Телемоста','title_from_telemost':True,'duration_minutes':60,'ui':2})
            reply(*recording_form(d));return None
        reply('Отправьте прямую ссылку Телемоста или выберите действие. '+('Диалог завершён.' if d is None else ''),menu(user));return None
    data=callback.get('data','')
    if not isinstance(data,str) or len(data.encode())>64:
        return callback['id'],'Кнопка устарела. Откройте /menu.'
    parts=data.split(':')
    try:
        if parts[0] in {'p','d'} and len(parts)==3:
            a=locked_action(s,parts[1])
            if not a or not owned(s,user,'meeting',a.meeting_id):raise ValueError('access')
            change_status(s,a,int(parts[2]),'in_progress' if parts[0]=='p' else 'done','telegram:'+user)
            reply(*tasks_view(s,user,'open',0));return callback['id'],'Статус сохранён'
        if len(parts)<2:raise ValueError('command')
        op=parts[1]
        if parts[0]=='v2':
            if live_callback(s,user,parts,reply) or telegram_results.callback(s,user,parts,update['update_id'],reply):
                return callback['id'],'Готово'
            if op not in {'confirm','back','partial','ops_yes','launch','title','duration','minutes'}:raise ValueError('command')
        elif parts[0]!='v1' or op in {'confirm','back','partial','ops_yes','launch','title','duration','minutes'}:
            raise ValueError('command')
        if op in {'ops','ops_stop','ops_yes','dur_extend','dur_stop'}:
            from app.recording_supervision import callback as supervision_callback
            supervision_callback(s,user,op,parts,update['update_id'],reply)
            return callback['id'],'Запрос проверен'
        if op in {'repair','repair_yes','repair_no'}:
            from app.recovery_control import callback as repair_callback
            repair_callback(s,user,op,parts,d,update['update_id'],reply)
            return callback['id'],'Запрос проверен'
        if op in {'menu','cancel'}:reset();reply(*home(s,user))
        elif op=='help':reply(help_text(),menu(user))
        elif op=='new':live_callback(s,user,['v2','liveconnect'],reply)
        elif op=='meetings':reply(*meetings_view(s,user,page_number(parts[2])))
        elif op=='tasks':reply(*tasks_view(s,user,parts[2],page_number(parts[3])))
        elif op=='status':reply(*home(s,user))
        elif op=='session':
            sid=str(UUID(parts[2]))
            if not owned(s,user,'session',sid):raise ValueError('access')
            c=s.get(TelegramCard,sid)
            if not c or c.user_id!=user or (c.snapshot or {}).get('id',sid)!=sid:raise ValueError('access')
            if (c.snapshot or {}).get('status') not in TERMINAL:c.settled=False
            reply(*card_view(s,user,c.snapshot if c and c.snapshot else {'id':sid,'status':'starting'}))
        elif op=='m':
            rid=str(UUID(parts[2]))
            if not owned(s,user,'meeting',rid):raise ValueError('access')
            reply(*meeting_view(s,user,rid))
        elif op in {'files','mdt','mda','mdr'}:
            from app.db import MeetingReport
            rid=str(UUID(parts[2]))
            report=s.get(MeetingReport,rid) if op=='mdr' else None
            mid=report.meeting_id if report else rid
            if op=='mdr' and not report:raise ValueError('export')
            if not owned(s,user,'meeting',mid):raise ValueError('access')
            if op=='files':
                m=s.get(Meeting,mid);rows=[]
                if m and m.transcript:rows.append([button('Транскрипт .md',f'v1:mdt:{mid}')])
                ready=list(s.scalars(select(MeetingReport).where(MeetingReport.meeting_id==mid,MeetingReport.status=='ready',MeetingReport.content.is_not(None)).order_by(MeetingReport.template_id)))
                rows += [[button(reports.CATALOG[r.template_id]['name']+' .md',f'v1:mdr:{r.id}')] for r in ready]
                if rows:rows.append([button('Все готовые разделы .md',f'v1:mda:{mid}')])
                rows.append([button('Назад к встрече',f'v1:m:{mid}')])
                reply('Выберите раздел для скачивания. Файл будет передан через Telegram; отправляйте его только нужным получателям.' if len(rows)>1 else 'Готовых разделов пока нет.',keyboard(rows))
            else:
                section=rid if op=='mdr' else 'transcript' if op=='mdt' else 'all'
                from app.telegram_exports import document
                document(s,user,mid,section)  # Check readiness before enqueueing; recheck ownership at delivery.
                s.add(TelegramEvent(event_key='export:'+str(update['update_id']),user_id=user,method='sendDocument',payload={'chat_id':u.chat_id,'meeting_id':mid,'section':section}))
                return callback['id'],'Файл готовится к отправке'
        elif op=='types':
            reply(*telegram_results.options(s,user,str(UUID(parts[2]))))
        elif op in {'stop','confirm','back','partial'}:
            from app.telegram_confirm import confirm
            confirm(s,user,parts,d,update['update_id'],reply)
        elif op in {'launch','title','duration','minutes'}:
            if (not d or d.revision!=parts[2] or d.data.get('ui')!=2 or len(parts)!=(4 if op=='minutes' else 3)
                or d.step!=('duration' if op=='minutes' else 'record')):raise ValueError('expired')
            if op=='launch':
                if d.step!='record':raise ValueError('step')
                prior=existing_recording(s,user,d.data['url'])
                if prior:
                    reset();reply(*card_view(s,user,prior.snapshot or {'id':prior.session_id,'status':'starting'}))
                    return callback['id'],'Открыта существующая сессия'
                cid=str(uuid4())
                s.add(TelegramCommand(id=cid,update_id=update['update_id'],user_id=user,kind='start',body={'url':d.data['url'],'title':d.data['title'],'title_from_telemost':d.data.get('title_from_telemost',True),'duration_minutes':d.data['duration_minutes'],'analysis_types':['tldr'],'recording_authorized':True,'command_key':cid}))
                s.add(TelegramResource(kind='session',resource_id=cid,user_id=user));s.add(TelegramCard(session_id=cid,user_id=user))
                s.add(TelegramResource(kind='brief',resource_id=cid,user_id=user))
                reset();reply('Проверяю возможность подключения. Запись еще не подтверждена.',menu(user))
            elif op=='title':
                if 'url' not in d.data:raise ValueError('step')
                d.step='title';reply('Напишите название встречи.',keyboard([[button('Отмена','v1:cancel')]]))
            elif op=='duration':
                if 'url' not in d.data:raise ValueError('step')
                d.step='duration';d.revision=str(uuid4());reply('Ожидаемая длительность встречи. Это не время автоматического выхода:',keyboard([[button(f'{n} минут',f'v2:minutes:{d.revision}:{n}')] for n in (15,30,60,90,120)]+[[button('Отмена','v1:cancel')]]))
            elif op=='minutes':
                n=int(parts[3])
                if d.step!='duration' or n not in {15,30,60,90,120}:raise ValueError('minutes')
                d.data={**d.data,'duration_minutes':n};d.step='record';d.revision=str(uuid4());reply(*recording_form(d))
        else:raise ValueError('command')
    except (ValueError,IndexError,KeyError):
        return callback['id'],'Кнопка недоступна или устарела. Откройте /menu.'
    return callback['id'],'Готово'


def page_number(value):
    number=int(value)
    if not 0<=number<=1000:raise ValueError('page')
    return number


def help_text():
    return ('СветЛановна · живые встречи\nПришлите ссылку Телемоста. Сначала получите разрешение всех участников. '
            'Впустите ассистента в звонок. Для остановки откройте карточку записи.\n\n'
            'Краткий итог придет в этот чат. Выберите дополнительные отчеты после итога. '
            'Файлы передаются через Telegram. Для загрузки аудио откройте Recap.\n\n'
            'Поручения из черновика утверждает человек в локальном приложении. '
            '/cancel закрывает диалог и не прерывает запись.')


def base_card_view(s,user,state):
    sid=state['id'];status=state['status'];rows=[]
    lines=session_summary(state)
    stale=state.get('_agent_issue') or state.get('_stop_uncertain')
    if status=='recording' and state.get('recording_issue'):
        lines.append('Последняя проверка выявила проблему с записью.' if stale else 'Ассистент во встрече. Есть проблема с записью.')
    if state.get('chunks'):lines.append(f"Сохранено фрагментов · {state['chunks']}")
    if not stale and state.get('capture_health') == 'rotating':
        lines.append('Сохраняем очередной файл. Запись звука продолжается.')
    if not stale and state.get('capture_health') in {'native_stopped','rotation_failed','ui_unavailable'}:
        lines.append('Ассистент остается во встрече. Запись требует проверки.')
    if status not in TERMINAL and state.get('chat_control_available') is False:
        lines.append('Чат Телемоста не подтвержден. Для остановки используйте кнопку ниже.')
    if state.get('recording_complete') is False:lines.append('Неполная запись: часть встречи отсутствует.')
    if state.get('capture_health') in {'failed','delayed','unavailable'}:
        lines.append('Аварийное сохранение недоступно или задерживается; состояние штатной записи показано выше.')
    if status=='failed':
        errors={'recording_import_rejected':'Импорт отклонен. Сохраненный файл требует проверки. Новая запись не нужна.',
                'room_in_use':'Эта встреча уже занята. Повторный запуск отклонен.',
                'agent_busy':'Все четыре места заняты или ожидают проверки. Новая запись не началась.' if size()==4 else 'Основной ассистент занят записью или завершением другой встречи. Этот запуск отклонён. Резервный рекордер не подключён к автоматическому запуску из Telegram.',
                'start_key_conflict':'Параметры этой команды отличаются от уже принятого запуска. Новый запуск не подтверждён; требуется проверка команды.',
                'start_conflict':'Сервис отклонил конфликтующий запуск. Причина занятости не подтверждена; требуется проверка.',
                'start_rejected':'Сервис отклонил запуск. Проверьте параметры и разрешение записи.',
                'waiting_room_timeout':'Не дождались допуска. Проверьте встречу и подключите ассистента заново.',
                'import_key_conflict':'Параметры повторного импорта отличаются. Нужна проверка в приложении.',
                'native_rotation_failed':'Не удалось продолжить запись. Проверьте сохраненную часть в приложении.',
                'continuous_recording_invalid':'Не удалось проверить полную аудиозапись. Проверьте сохраненную часть в приложении.',
                'start_result_unknown':'Результат запуска не подтверждён. Проверяем прежнюю сессию; не создавайте новый запуск до проверки.'}
        lines.append(errors.get(state.get('error_code'),'Подключение или запись прерваны. Проверьте встречу и попробуйте новый запуск.'))
        if state.get('error_code')=='agent_busy':
            for other in s.scalars(select(TelegramCard).where(TelegramCard.user_id==user,TelegramCard.session_id!=sid,
                    TelegramCard.snapshot['status'].as_string().not_in(TERMINAL)).order_by(TelegramCard.updated_at.desc()).limit(5)):
                snapshot=other.snapshot or {}
                if snapshot.get('status') in SESSION_LABELS and snapshot['status'] not in TERMINAL and owned(s,user,'session',other.session_id):
                    rows.append([button('Открыть: '+(snapshot.get('title') or 'текущая сессия')[:40],f'v1:session:{other.session_id}')])
    if status not in TERMINAL and status not in {'saved','uploading','finishing','stopping'}:
        rows.append([button('Завершить и обработать',f'v1:stop:{sid}')])
    if status=='partial_saved' and state.get('recording_complete') is False and not s.get(RecordingImport,sid):
        rows.append([button('Обработать сохраненную часть…',f'v2:partial:{sid}')])
    mid=state.get('meeting_id')
    if mid and owned(s,user,'meeting',mid):
        m=s.get(Meeting,mid)
        if m:
            lines.append(MEETING_LABELS.get(m.status,'Обработка'))
            analysis=reports.state(s,mid)
            lines.append(f"Отчеты · готово {sum(r['status']=='ready' for r in analysis['reports'])} из {len(analysis['reports'])}")
            rows.append([button('Встреча и отчеты',f'v1:m:{mid}')])
    rows.append([button('Обновить',f'v1:session:{sid}'),button('Главное меню','v1:menu')])
    return '\n'.join(lines),keyboard(rows)


def command_one(client,allowed_users=None):
    with Session.begin() as s:
        cmd=s.scalar(select(TelegramCommand).where(TelegramCommand.status=='pending',TelegramCommand.next_attempt<=now()).order_by(TelegramCommand.next_attempt).with_for_update(skip_locked=True).limit(1))
        if not cmd:return False
        user=s.get(TelegramUser,cmd.user_id)
        if (not user or not user.active or user.user_id!=user.chat_id
                or (allowed_users is not None and cmd.user_id not in allowed_users)):
            cmd.status='cancelled';return True
        if cmd.kind=='operator_stop':
            from app.recording_supervision import dispatch_stop
            return dispatch_stop(s,cmd,client)
        if cmd.kind in {'repair_prepare','repair'}:
            from app.recovery_control import dispatch as dispatch_repair
            return dispatch_repair(s,cmd,client)
        target=cmd.body.get('confirmed_target')
        if not (cmd.kind=='start' or (cmd.kind=='stop' and target in {'entry','recording'})
                or (cmd.kind=='import' and target=='partial')):
            cmd.status='failed';return True
        sid=cmd.id if cmd.kind=='start' else cmd.body.get('session_id')
        if not sid or (cmd.kind=='import' and (cmd.attempts or s.get(RecordingImport,sid))):
            cmd.status='cancelled';return True
        if not owned(s,cmd.user_id,'session',sid):cmd.status='failed';return True
        cmd.attempts+=1
        try:
            if cmd.kind=='start':
                response=client.get(API+'/api/telemost/sessions/'+sid)
                if response.status_code==404:
                    response=client.post(API+'/api/telemost/sessions',json=cmd.body)
            else:
                endpoint={'entry':'cancel-entry','recording':'stop','partial':'accept-partial'}[target]
                response=client.post(API+'/api/telemost/sessions/'+sid+'/'+endpoint,json={})
            if cmd.kind=='stop' and target=='recording' and response.status_code==404:
                uncertain_stop(s,sid,'session_missing')
                command_retry(s,cmd)
                return True
            response.raise_for_status();state=response.json()
            if not isinstance(state,dict) or state.get('id')!=sid:raise ValueError('session_mismatch')
            state=confirmed_snapshot(state)
            if cmd.kind=='stop' and state['status'] not in STOP_CONFIRMED:
                uncertain_stop(s,sid,'unexpected_response')
                command_retry(s,cmd)
                return True
            cmd.status='done'
            card=s.get(TelegramCard,sid)
            if card:card.snapshot=state;card.settled=False
        except httpx.HTTPStatusError as error:
            if 400<=error.response.status_code<500 and error.response.status_code!=429:
                cmd.status='failed'
                if cmd.kind=='start':
                    card=s.get(TelegramCard,sid)
                    if card:
                        card.snapshot={'id':sid,'title':cmd.body.get('title'),'status':'failed','error_code':start_rejection(error.response)}
                        card.settled=False
                else:
                    emit(s,cmd.user_id,'command-error:'+cmd.id,'Команда не выполнена. Состояние записи могло измениться; откройте её карточку.',keyboard([[button('Открыть сессию',f'v1:session:{sid}')]]))
            else:
                if cmd.kind=='stop':uncertain_stop(s,sid,'unavailable')
                command_retry(s,cmd)
        except (httpx.RequestError,ValueError,KeyError) as error:
            if cmd.kind=='stop':uncertain_stop(s,sid,'unavailable' if isinstance(error,httpx.RequestError) else 'unexpected_response')
            command_retry(s,cmd)
        return True


def command_retry(s,cmd):
    if cmd.kind=='import':
        # The POST may have succeeded. Never replay it on a timeout.
        cmd.status='failed'
        sid=cmd.body['session_id']
        card=s.get(TelegramCard,sid)
        if card:
            card.snapshot={**card.snapshot,'_agent_issue':'unavailable'}
            card.settled=False
        emit(s,cmd.user_id,'import-unknown:'+cmd.id,
             'Подтверждения импорта пока нет. Повторную задачу не создаю.',
             keyboard([[button('Проверить импорт','v2:liveimport:'+sid)]]))
        return
    # Continue reconciliation of an uncertain start; never issue a new UUID automatically.
    cmd.next_attempt=now()+timedelta(seconds=min(120,5*2**min(cmd.attempts,5)))
    if cmd.attempts==3:
        message=('Результат остановки пока неизвестен. Повторяем запрос для этой сессии.' if cmd.kind=='stop' else
                 'Ответ сервиса задерживается. Проверяем результат прежней команды; новая встреча не создаётся.')
        emit(s,cmd.user_id,'command-delayed:'+cmd.id,message,menu())
    if cmd.attempts>=10:
        cmd.status='failed'
        card=s.get(TelegramCard,cmd.id)
        if card and cmd.kind=='start':card.snapshot={'id':cmd.id,'status':'failed','error_code':'start_result_unknown'}
        message=('Не удалось подтвердить остановку выбранной записи. Ее состояние остается неизвестным.' if cmd.kind=='stop' else
                 'Результат команды пока не подтверждён. Проверьте состояние сервиса в приложении.')
        emit(s,cmd.user_id,'command-unknown:'+cmd.id,message,menu())


def watch_cards(client):
    with Session() as s:
        ids=list(s.scalars(select(TelegramCard.session_id).join(TelegramUser).where(TelegramUser.active.is_(True),TelegramCard.settled.is_(False)).limit(500)))
    for sid in ids:
        issue=None;fetched=False;requested_at=None
        with Session() as s:
            card=s.get(TelegramCard,sid);old=card.snapshot or {}
            if old.get('status') in TERMINAL and old.get('error_code')!='start_result_unknown' and not old.get('_agent_issue') and not old.get('_stop_uncertain'):state=old
            else:
                fetched=True
                requested_at=now().timestamp()
                try:
                    response=client.get(API+'/api/telemost/sessions/'+sid)
                    if response.status_code!=200:
                        issue='session_missing' if response.status_code==404 else 'unavailable'
                    else:
                        state=response.json()
                        if not isinstance(state,dict) or state.get('id')!=sid or state.get('status') not in SESSION_LABELS:
                            issue='unexpected_response'
                except (httpx.RequestError,ValueError,KeyError):issue='unavailable'
        with Session.begin() as s:
            card=s.scalar(select(TelegramCard).where(TelegramCard.session_id==sid).with_for_update())
            if not card or not owned(s,card.user_id,'session',sid):continue
            if fetched and (card.snapshot or {}).get('_agent_confirmed_at',0)>requested_at:
                state=card.snapshot  # A command received newer evidence while this GET was in flight.
            elif issue:
                state={'id':sid,'status':'starting',**(card.snapshot or {}),'_agent_issue':issue}
            elif fetched:
                state=confirmed_snapshot(state,card.snapshot)
            else:
                state=card.snapshot
            if state.get('id')!=sid:continue
            card.snapshot=state
            from app.recovery_notifications import queue_recovery_notice
            queue_recovery_notice(s, state.get("recovery_event"))
            mid=state.get('meeting_id')
            push=owned(s,card.user_id,'brief',sid)
            if mid:
                receipt=s.get(RecordingImport,sid)
                resource=s.get(TelegramResource,('meeting',mid))
                if (not receipt or receipt.meeting_id!=mid or s.get(RecapImport,sid)
                        or (resource and resource.user_id!=card.user_id)):
                    # Do not infer the destination from an unverified recorder response.
                    emit(s,card.user_id,'binding-error:'+sid,
                         'Не удалось подтвердить связь встречи и записи. Итог не отправлен.')
                    continue
                if not resource:s.add(TelegramResource(kind='meeting',resource_id=mid,user_id=card.user_id));s.flush()
            text,markup=card_view(s,card.user_id,state)
            fp=hashlib.sha256(json.dumps([text,markup],ensure_ascii=False).encode()).hexdigest()
            m=s.get(Meeting,mid) if mid else None
            analysis=reports.state(s,mid) if m else None
            if push and analysis:
                summary=next((r for r in analysis['reports'] if r['id']=='tldr'),None)
                if summary and summary['status']=='ready' and (summary['content'] or '').strip():
                    # Supersede a delayed status snapshot, especially after Telegram 429.
                    for old_card in s.scalars(select(TelegramEvent).where(
                            TelegramEvent.card_id==sid, TelegramEvent.status=='pending')):
                        old_card.status='cancelled'
                    # A posted progress card must not stay at "transcribing".
                    # Keep the existing brief-only flow when no card was posted.
                    if card.message_id and card.fingerprint != fp:
                        emit(s,card.user_id,f'final-card:{sid}:{card.message_id}:{fp[:16]}',
                             text,markup,card.message_id,sid,fp,'result_ready')
                    telegram_results.schedule(s,card.user_id,mid,sid=sid)
                    card.settled=True
                    continue
                if (m.status=='failed' and not m.transcript) or not summary or summary['status'] in {'failed','ready'}:
                    emit(s,card.user_id,'brief-unavailable:'+mid,
                         'Краткий итог не готов. Проверьте обработку встречи.',
                         keyboard([[button('К встрече','v1:m:'+mid)]]))
                    card.settled=True
                    continue
                # A ready transcript is not a result. Wait for the short draft.
                if m.status in {'ready','failed'}:continue
            stage=json.dumps([state['status'],state.get('capture_health'),m.status if m else None,analysis['status'] if analysis else None,state.get('_agent_issue'),state.get('_stop_uncertain')])
            pending=s.scalar(select(TelegramEvent.id).where(TelegramEvent.card_id==sid,TelegramEvent.status=='pending'))
            if not pending and fp!=card.fingerprint and (stage!=card.stage or (now()-card.updated_at).total_seconds()>=60):
                key=f'card:{sid}:{int(card.updated_at.timestamp()*1000000)}:{fp[:16]}'
                emit(s,card.user_id,key,text,markup,card.message_id,sid,fp,stage)
            if m and m.status in {'ready','failed'}:
                emit(s,card.user_id,f'transcript:{mid}:{m.status}',
                    'Транскрипт вашей встречи готов. Разборы могут ещё обрабатываться.' if m.status=='ready' else 'Ошибка транскрибации вашей встречи. Проверьте запись в приложении.',
                    keyboard([[button('Статус встречи',f'v1:m:{mid}')]]))
            if analysis and analysis['status'] in {'ready','failed'}:
                emit(s,card.user_id,f'analysis:{mid}:{analysis["status"]}:{hashlib.sha256(json.dumps([r["id"] for r in analysis["reports"]]).encode()).hexdigest()[:12]}',
                    'Разборы вашей встречи готовы в локальном приложении.' if analysis['status']=='ready' else 'Часть разборов не завершилась. Проверьте статусы выбранных типов.',
                    keyboard([[button('Статус разборов',f'v1:m:{mid}')]]))

            if not pending and fp==card.fingerprint and state['status'] in TERMINAL and state.get('error_code')!='start_result_unknown' and not state.get('_agent_issue') and not state.get('_stop_uncertain'):
                if not mid or (m and (m.status=='failed' or (analysis and analysis['status'] in {'ready','failed'}))):
                    card.settled=True
