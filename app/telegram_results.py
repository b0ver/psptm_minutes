"""Private, ordered result delivery for live meetings. Persist references, never report bodies."""
from uuid import UUID

from sqlalchemy import select, func, exists

from app import reports
from app.db import (Meeting, MeetingReport, RecordingImport, RecapImport, TelegramEvent,
                    TelegramResource, TelegramCard, now)
from app.telegram_reports import brief, report_names, suggestions


def live_meeting(column):
    return ~exists().where(RecapImport.meeting_id == column)


def verified_session(s, user, sid, mid):
    from app.telegram_ui import owned
    receipt = s.get(RecordingImport, sid)
    card = s.get(TelegramCard, sid)
    return bool(receipt and receipt.meeting_id == mid and not s.get(RecapImport, sid)
                and card and card.user_id == user and owned(s, user, 'session', sid)
                and owned(s, user, 'brief', sid) and owned(s, user, 'meeting', mid))


def _event(s, user, key, method, data, status='pending'):
    if not s.scalar(select(TelegramEvent.id).where(TelegramEvent.event_key == key)):
        s.add(TelegramEvent(user_id=user, event_key=key, method=method, status=status,
                            payload={'chat_id': user, **data}))


def schedule(s, user, mid, *, sid=None, request=None):
    """Only new, consented sessions opt into push. Old meetings need a private request."""
    from app.telegram_ui import owned
    if not owned(s, user, 'meeting', mid) or (sid and not verified_session(s, user, sid, mid)):
        raise ValueError('access')
    key = f'brief:{user}:{mid}' if sid else f'open-brief:{user}:{request}'
    if not sid:
        if s.scalar(select(TelegramEvent.id).where(
                TelegramEvent.method.in_(['brief','options']), TelegramEvent.status=='pending',
                TelegramEvent.user_id==user, TelegramEvent.payload['meeting_id'].as_string()==mid)):
            raise ValueError('delivery_pending')
        if not s.scalar(select(MeetingReport.id).where(
                MeetingReport.meeting_id==mid, MeetingReport.template_id=='tldr',
                MeetingReport.status=='ready', func.length(func.trim(MeetingReport.content))>0)):
            raise ValueError('summary_unavailable')
    _event(s, user, key, 'brief', {'meeting_id': mid, 'session_id': sid})


def _counts(s, user):
    counts = (select(MeetingReport.template_id, func.count())
              .join(TelegramEvent, TelegramEvent.payload['section'].as_string() == MeetingReport.id)
              .where(TelegramEvent.user_id == user, TelegramEvent.event_key.like('choice:%'),
                     TelegramEvent.method == 'sendDocument')
              .group_by(MeetingReport.template_id))
    return dict(s.execute(counts).all())


def choices_open(s, user, mid):
    # For newly consented live sessions the first options message must arrive
    # before even a stale menu can request a document. Archives remain readable.
    sid = s.scalar(select(RecordingImport.session_id).where(RecordingImport.meeting_id == mid))
    if not sid or not s.get(TelegramResource, ('brief', sid)):
        return True
    return verified_session(s, user, sid, mid) and bool(s.scalar(select(TelegramEvent.id).where(
        TelegramEvent.user_id == user, TelegramEvent.method == 'options', TelegramEvent.status == 'sent',
        TelegramEvent.payload['meeting_id'].as_string() == mid)))


def options(s, user, mid, page=None, *, delivery=False):
    from app.telegram_ui import button, keyboard, owned
    if not owned(s, user, 'meeting', mid):
        raise ValueError('access')
    if not delivery and not choices_open(s, user, mid):
        raise ValueError('summary_pending')
    names = report_names()
    keys = list(names)
    popular = page is None
    if not popular and not 0 <= page < (len(keys) + 5) // 6:
        raise ValueError('page')
    shown = suggestions(_counts(s, user)) if popular else keys[page * 6:page * 6 + 6]
    rows = [[button(names[key], f'v2:ask:{mid}:{key}')] for key in shown]
    if popular:
        rows.append([button('Все отчеты', f'v2:all:{mid}:0')])
    else:
        nav = []
        if page:
            nav.append(button('Назад', f'v2:all:{mid}:{page - 1}'))
        if (page + 1) * 6 < len(keys):
            nav.append(button('Далее', f'v2:all:{mid}:{page + 1}'))
        rows += [nav, [button('Частые отчеты', f'v2:options:{mid}')]]
    rows.append([button('К встрече', f'v1:m:{mid}')])
    title = s.get(Meeting, mid).title
    return (f'{title}\nКакой отчет подготовить?\nПришлю выбранный файл сюда. '
            'Все выводы и поручения остаются черновиками.', keyboard(rows))


def outgoing(s, event):
    """Resolve immediately before sending. Telegram never receives internal event fields."""
    from app.telegram_ui import owned
    user, payload = event.user_id, event.payload
    mid, sid = payload['meeting_id'], payload['session_id']
    if not owned(s, user, 'meeting', mid) or (sid and not verified_session(s, user, sid, mid)):
        raise ValueError('access')
    if event.method == 'options':
        text, markup = options(s, user, mid, delivery=True)
        return {'chat_id': user, 'text': text, 'reply_markup': markup}
    summary = s.scalar(select(MeetingReport).where(
        MeetingReport.meeting_id == mid, MeetingReport.template_id == 'tldr',
        MeetingReport.status == 'ready'))
    if not summary or not summary.content:
        raise ValueError('summary_unavailable')
    receipt = s.scalar(select(RecordingImport).where(RecordingImport.meeting_id == mid))
    text = brief(summary.content, partial=bool(receipt and not receipt.complete))
    title = ' '.join(s.get(Meeting, mid).title.split())[:100]
    return {'chat_id': user, 'text': text.replace('\n', '\n' + title + '\n', 1),
            'link_preview_options': {'is_disabled': True}}


def after_brief(s, event):
    # Not runnable while a summary is delayed, rejected, or rate-limited.
    _event(s, event.user_id, 'options:' + event.event_key, 'options', event.payload)


def choose(s, user, mid, template):
    from app.telegram_ui import button, keyboard, owned
    if template not in report_names() or not owned(s, user, 'meeting', mid):
        raise ValueError('access')
    m = s.scalar(select(Meeting).where(Meeting.id == mid).with_for_update())
    if not m or not m.transcript or not choices_open(s, user, mid):
        raise ValueError('transcript_unavailable')
    key = f'choice:{user}:{mid}:{template}'
    prior = s.scalar(select(TelegramEvent).where(TelegramEvent.event_key == key))
    if not prior:
        query = select(MeetingReport).where(MeetingReport.meeting_id == mid,
                                           MeetingReport.template_id == template)
        row = s.scalar(query)
        if row and row.status == 'failed':
            return ('Отчет не готов. Повторную задачу не создаю.',
                    keyboard([[button('К встрече', f'v1:m:{mid}')]]))
        if not row:
            reports.enqueue(s, m, [template])
            row = s.scalar(query)
        _event(s, user, key, 'sendDocument', {'meeting_id': mid, 'section': row.id},
               'pending' if row.status == 'ready' else 'waiting')
        text = 'Пришлю файл в этот чат.' if row.status == 'ready' else 'Запрос принят. Пришлю файл, когда отчет будет готов.'
    else:
        text = 'Вы уже запросили этот отчет. Повторную задачу не создаю.'
    return (f'{report_names()[template]} · Черновик\n{text}', keyboard([
        [button('Еще отчет', f'v2:options:{mid}')],
        [button('Готовые файлы', f'v1:files:{mid}'), button('К встрече', f'v1:m:{mid}')]]))


def promote_files(s):
    """Watch only explicitly requested files. No polling of old recording cards."""
    from app.telegram_ui import button, keyboard, emit, owned
    events = s.execute(select(TelegramEvent, MeetingReport)
        .outerjoin(MeetingReport, MeetingReport.id == TelegramEvent.payload['section'].as_string())
        .where(TelegramEvent.status == 'waiting', TelegramEvent.event_key.like('choice:%'),
               (MeetingReport.status.in_(['failed', 'ready']) | MeetingReport.id.is_(None)))
        .with_for_update(of=TelegramEvent, skip_locked=True).limit(100))
    for event, report in events:
        mid = event.payload['meeting_id']
        if not report or report.meeting_id != mid or not owned(s, event.user_id, 'meeting', mid):
            event.status = 'cancelled'
        elif report.status == 'ready':
            event.status, event.next_attempt = 'pending', now()
        else:
            event.status = 'failed'
            emit(s, event.user_id, 'failed:' + event.event_key,
                 'Отчет не готов. Проверьте статус в карточке встречи.',
                 keyboard([[button('К встрече', f'v1:m:{mid}')]]))


def callback(s, user, parts, update_id, reply):
    if len(parts) < 3 or parts[0] != 'v2' or parts[1] not in {'brief','options','all','ask'}:
        return False
    mid, op = str(UUID(parts[2])), parts[1]
    if op == 'brief' and len(parts) == 3:
        schedule(s, user, mid, request=update_id)
    elif op == 'options' and len(parts) == 3:
        reply(*options(s, user, mid))
    elif op == 'all' and len(parts) == 4:
        reply(*options(s, user, mid, int(parts[3])))
    elif op == 'ask' and len(parts) == 4:
        reply(*choose(s, user, mid, parts[3]))
    else:
        raise ValueError('command')
    return True
