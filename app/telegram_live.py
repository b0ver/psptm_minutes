"""Private live-session screens. No calls to the recorder or writes to its queue."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import String, and_, cast, func, or_, select

from app.db import (CalendarOccurrence, RecapImport, RecordingImport, RecordingSupervision,
                    TelegramCard, TelegramEvent, TelegramResource, TelegramUser, now)
from app.recording_supervision import (FIRST_SECONDS, FRESH_SECONDS, extension_seconds,
                                       private_operator, stop_requested)

MSK = timezone(timedelta(hours=3))
PENDING_ENTRY = {'starting', 'opening', 'preparing', 'waiting_host'}
PAGE = 5


def _time(value):
    if type(value) not in (int, float):
        return None
    try:
        return datetime.fromtimestamp(value, MSK)
    except (ValueError, OverflowError, OSError):
        return None


def _fresh(confirmed, at):
    return confirmed is not None and 0 <= (at - confirmed).total_seconds() <= FRESH_SECONDS


def _snapshot(state):
    """Apply the freshness bound to cached active states, never to immutable outcomes."""
    from app.telegram_ui import TERMINAL
    if state.get('status') not in TERMINAL and not state.get('_agent_issue'):
        if not _fresh(_time(state.get('_agent_confirmed_at')), now()):
            return {**state, '_agent_issue': 'stale'}
    return state


def _uncertain(state):
    return (state.get('_agent_issue') or state.get('_stop_uncertain')
            or state.get('error_code') == 'start_result_unknown' or state.get('recovery_pending'))


def _long(state):
    start = _time(state.get('recording_started_at'))
    return (state.get('status') == 'recording' and not _uncertain(state) and start
            and (now() - start).total_seconds() > FIRST_SECONDS)


def _audio_warning(state):
    return (state.get('status') == 'recording' and not _uncertain(state)
            and (state.get('recording_issue') or state.get('recording_complete') is False
                 or state.get('capture_health') not in {'healthy', 'rotating'}))


def _meta(state, calendar):
    started = _time(state.get('recording_started_at'))
    stamp = started or _time(state.get('created_at'))
    fields = ['Календарь' if calendar else 'Вы']
    if stamp:
        fields.append(('Начало ' if started else 'Запрос ') + stamp.strftime('%d.%m %H:%M МСК'))
    return ' · '.join(fields)


def _label(state):
    if _uncertain(state):
        return 'Статус не подтвержден'
    if _audio_warning(state):
        return 'Проверить звук'
    if _long(state):
        return 'Больше 90 мин'
    return {
        'starting': 'Запуск', 'opening': 'Подключение', 'preparing': 'Подготовка',
        'waiting_host': 'Ждет допуска', 'joined': 'Вход выполнен', 'recording': 'Идет запись',
        'stopping': 'Остановка', 'finishing': 'Сохранение', 'saved': 'Файл сохранен',
        'uploading': 'Импорт', 'uploaded': 'Файл принят', 'cancelled': 'Отменено',
        'failed': 'Ошибка', 'partial_saved': 'Часть сохранена', 'upload_uncertain': 'Проверить импорт',
    }.get(state.get('status'), 'Статус неизвестен')


def _finished():
    from app.telegram_ui import TERMINAL
    snap = TelegramCard.snapshot
    return and_(func.coalesce(snap['status'].as_string().in_(TERMINAL), False),
                snap['_agent_issue'].as_string().is_(None),
                snap['_stop_uncertain'].as_string().is_(None),
                snap['error_code'].as_string().is_distinct_from('start_result_unknown'),
                snap['recovery_pending'].as_string().is_distinct_from('true'))


def _active_slot(s):
    """An observed busy recorder is evidence. Missing observations never prove vacancy.

    Select only the metadata required for shared occupancy, not other users' titles,
    links, meetings or Telegram identities. Do not expose the session key in a button.
    """
    from app.telegram_ui import SESSION_LABELS, TERMINAL
    from app.recorder_pool import size, occupied
    if size()==4:
        busy=occupied(s)
        return busy[0].session_id if len(busy)==4 else None
    at = now()
    snap = TelegramCard.snapshot
    query = select(TelegramCard.session_id, snap['_agent_confirmed_at'].as_string()).where(
        snap['status'].as_string().in_(SESSION_LABELS.keys() - TERMINAL),
        snap['id'].as_string() == TelegramCard.session_id,
        snap['recovery_pending'].as_string().is_distinct_from('true'),
        snap['_agent_issue'].as_string().is_(None),
        snap['_stop_uncertain'].as_string().is_(None))
    for sid, confirmed in s.execute(query):
        try:
            if _fresh(_time(float(confirmed)), at):
                return sid
        except (ValueError, TypeError):
            continue
    return s.scalar(select(RecordingSupervision.session_id).where(
        RecordingSupervision.observed_status.in_({'recording', 'stopping', 'finishing', 'saved', 'uploading'}),
        RecordingSupervision.observed_at.between(at - timedelta(seconds=FRESH_SECONDS), at)).limit(1))


def _watch_token(user, sid):
    return sha256(f'{user}:{sid}'.encode()).hexdigest()[:20]


def _subscription(s, user):
    return s.scalar(select(TelegramEvent).where(
        TelegramEvent.user_id == user, TelegramEvent.status == 'watching',
        TelegramEvent.event_key.like('live-slot:%')).with_for_update())


def _watch_button(watch):
    from app.telegram_ui import button
    return button('Отменить уведомление', f'v2:livecancel:{watch.id}')


def _connect(s, user, reply, subscribe=None):
    from app.telegram_ui import button, keyboard, set_dialog
    if subscribe is not None:
        # Serialize first subscription and re-subscription for one private account.
        s.execute(select(TelegramUser.user_id).where(TelegramUser.user_id == user).with_for_update())
    slot = _active_slot(s)
    watch = _subscription(s, user)
    rows = []
    if subscribe is not None:
        if not slot or subscribe != _watch_token(user, slot):
            raise ValueError('stale')
        if not watch:
            # One durable unsent notification, with no URL or credentials. The ordinary
            # dispatcher only accepts 'pending'. This never reserves or starts anything.
            watch = TelegramEvent(
                user_id=user, method='sendMessage', status='watching',
                event_key=f'live-slot:{user}:{slot}:{uuid4()}',
                payload={'chat_id': user, 'text': 'Предыдущая сессия завершена. Место не забронировано. '
                         'Чтобы подключиться, снова пришлите ссылку Телемоста.',
                         'reply_markup': keyboard([[button('К записям', 'v2:live')]])})
            s.add(watch)
            s.flush()
    if slot:
        text = 'Ассистент занят. Новая запись не началась. Автозапуска нет.'
        if not watch:
            rows.append([button('Сообщить, когда освободится', 'v2:livewatch:' + _watch_token(user, slot))])
    else:
        text = ('Свободное место пока не подтверждено. Пришлите прямую ссылку Телемоста. '
                'Проверю, есть ли у вас такая запись. Перед запуском попрошу подтвердить разрешение.')
        set_dialog(s, user, 'link', {})
    if watch:
        text += '\nСообщу, когда получу подтверждение завершения. Ссылку нужно будет прислать заново.'
        rows.append([_watch_button(watch)])
    reply(text, keyboard(rows + [[button('К записям', 'v2:live')]]))


def check_notifications(s):
    """Only queue a notice on positive completion evidence, even after restart."""
    from app.telegram_ui import TERMINAL
    waiting = list(s.scalars(select(TelegramEvent).where(
        TelegramEvent.status == 'watching', TelegramEvent.event_key.like('live-slot:%')
    ).with_for_update(skip_locked=True)))
    if not waiting or _active_slot(s):
        return
    for event in waiting:
        user = s.get(TelegramUser, event.user_id)
        if not user or not user.active or user.user_id != user.chat_id:
            event.status = 'cancelled'
            continue
        sid = event.event_key.split(':')[2]
        finished = s.scalar(select(TelegramCard.session_id).where(
            TelegramCard.session_id == sid, TelegramCard.snapshot['id'].as_string() == sid, _finished()))
        observed = s.get(RecordingSupervision, sid)
        from app.recorder_pool import size
        if size()==4 or finished or (observed and observed.observed_status in TERMINAL and observed.observed_at >= event.next_attempt):
            event.status, event.next_attempt = 'pending', now()


def home(s, user, page=0, completed=False):
    from app.recovery_notifications import configured_calendar_owners
    from app.telegram_ui import button, keyboard, menu, owned
    terminal = _finished()
    subscriptions = [sid for sid, owner in configured_calendar_owners().items() if owner == user]
    mine = (select(TelegramCard, CalendarOccurrence.id)
            .join(TelegramResource, and_(TelegramResource.kind == 'session',
                  TelegramResource.resource_id == TelegramCard.session_id))
            .outerjoin(CalendarOccurrence, CalendarOccurrence.session_id == TelegramCard.session_id)
            .where(TelegramCard.user_id == user, TelegramResource.user_id == user,
                   or_(CalendarOccurrence.id.is_(None), CalendarOccurrence.subscription_id.in_(subscriptions)),
                   or_(TelegramCard.snapshot['id'].as_string() == TelegramCard.session_id,
                       cast(TelegramCard.snapshot, String) == '{}')))
    cards = s.execute(mine.where(terminal if completed else ~terminal)
                      .order_by(TelegramResource.created_at.desc(), TelegramCard.session_id)
                      .offset(page * PAGE).limit(PAGE + 1)).all()
    rows = []
    if completed:
        lines = ['СветЛановна · Завершенные']
    else:
        from app.recorder_pool import size, occupied
        if size()==4:
            lines = ['СветЛановна · Телемост', f'Общие места · занято или ожидает проверки {len(occupied(s))} из 4.',
                     'Доступность проверю при запуске.']
        else:
            lines = ['СветЛановна · Телемост', 'Общие места · занято 1 из 1.' if _active_slot(s)
                 else 'Свободное место пока не подтверждено.',
                 'Бот обслуживает одну встречу одновременно. В плане 4 общих места.']
    if not cards:
        lines.append('У вас нет завершенных записей.' if completed else 'У вас нет текущих записей.')
    for card, calendar in cards[:PAGE]:
        sid = card.session_id
        if not owned(s, user, 'session', sid):
            continue
        state = _snapshot(card.snapshot or {})
        title = ' '.join((state.get('title') or 'Телемост').split())
        label = f'№{sid[:8]} · {title[:22]} · {_label(state)}'
        rows.append([button(label, 'v1:session:' + sid)])
        meta = _meta(state, calendar)
        start = _time(state.get('recording_started_at'))
        if start and state.get('status') == 'recording' and not _uncertain(state):
            meta += f' · {max(0, int((now()-start).total_seconds()//60))} мин'
        lines.append(f'№{sid[:8]} · {meta}')
    route = 'v2:livedone:' if completed else 'v2:live:'
    nav = []
    if page:
        nav.append(button('Назад', route + str(page - 1)))
    if len(cards) > PAGE:
        nav.append(button('Далее', route + str(page + 1)))
    if nav:
        rows.append(nav)
    if completed:
        rows.append([button('К записям', 'v2:live')])
    else:
        rows.append([button('Подключить к Телемосту', 'v2:liveconnect')])
        watch = _subscription(s, user)
        if watch:
            rows.append([_watch_button(watch)])
        count = s.scalar(select(func.count()).select_from(mine.where(terminal).subquery()))
        if count:
            rows.append([button(f'Завершенные · {count}', 'v2:livedone:0')])
        for row in menu(user)['inline_keyboard']:
            extra = [b for b in row if b['callback_data'] not in {'v1:new', 'v1:status', 'v2:live', 'v2:liveconnect'}]
            if extra:
                rows.append(extra)
    return '\n'.join(lines), keyboard(rows)


def _checkpoint(state):
    stamp = _time(state.get('last_checkpoint_at'))
    created = _time(state.get('created_at'))
    count = state.get('chunks')
    if not stamp or stamp > now() or (created and stamp < created) or type(count) is not int or count < 1:
        return 'Время последнего сохраненного фрагмента неизвестно.'
    return 'Последнее подтверждение сохранения · ' + stamp.strftime('%d.%m %H:%M МСК') + '.'


def card_view(s, user, state):
    from app.telegram_ui import base_card_view, button, owned
    sid = state['id']
    card = s.get(TelegramCard, sid)
    if (not owned(s, user, 'session', sid) or not card or card.user_id != user
            or card.snapshot and card.snapshot.get('id') != sid):
        raise ValueError('access')
    state = _snapshot(state)
    text, markup = base_card_view(s, user, state)
    rows = markup['inline_keyboard']
    calendar = s.scalar(select(CalendarOccurrence.id).where(CalendarOccurrence.session_id == sid))
    lines = [f'№{sid[:8]} · {_meta(state, calendar)}', text]
    if state['status'] in PENDING_ENTRY and not _uncertain(state):
        lines.append('Запись еще не началась.')
        for row in rows:
            for item in row:
                if item['callback_data'] == 'v1:stop:' + sid:
                    item['text'] = 'Отменить подключение…'
    if _long(state):
        lines.append('Запись идет больше 90 минут. Без ответа она продолжится. '
                     'После двух часов расшифровка может быть недоступна.')
        row = s.get(RecordingSupervision, sid)
        if (row and row.decision == 'open' and row.observed_status == 'recording'
                and _fresh(row.observed_at, now()) and private_operator(s, user)
                and not s.scalar(select(stop_requested(sid)))):
            if now() > row.due_at:
                rows.insert(0, [button(f'Напомнить через {extension_seconds() // 60} мин',
                                       f'v1:dur_extend:{sid}:{row.generation}')])
            else:
                lines.append('Следующее напоминание · ' + row.due_at.astimezone(MSK).strftime('%H:%M МСК') + '.')
    if _audio_warning(state):
        lines += ['Запись звука не подтверждена.', _checkpoint(state)]
        rows.insert(0, [button('Проверить сохранение', 'v2:liveverify:' + sid)])
    if (state['status'] in {'partial_saved', 'upload_uncertain'}
            or state.get('error_code') == 'recording_import_rejected'):
        rows.insert(0, [button('Проверить импорт', 'v2:liveimport:' + sid)])
    for row in rows:
        for i, item in enumerate(row):
            if item['callback_data'] in {'v1:menu', 'v1:status'}:
                row[i] = button('К записям', 'v2:live')
    return '\n'.join(lines), markup


def _verify(s, user, op, sid, reply):
    from app.telegram_ui import button, keyboard, owned
    card = s.get(TelegramCard, sid)
    if not card or card.user_id != user or not owned(s, user, 'session', sid):
        raise ValueError('access')
    state = card.snapshot or {}
    if state.get('id') != sid:
        raise ValueError('identity')
    rows = []
    if op == 'liveverify':
        text = (_checkpoint(state) + '\nЭто последние данные о сохранении. '
                'Полнота записи не подтверждена. Новую запись не запускали.')
    else:
        receipt = s.get(RecordingImport, sid)
        if (receipt and not s.get(RecapImport, sid) and owned(s, user, 'meeting', receipt.meeting_id)
                and state.get('meeting_id') in {None, receipt.meeting_id}):
            text = 'Импорт подтвержден.' if receipt.complete else 'Импорт части записи подтвержден.'
            rows.append([button('К встрече', 'v1:m:' + receipt.meeting_id)])
        else:
            text = 'Подтверждения импорта пока нет.'
        text += ' Повторную задачу не создавали.'
    rows += [[button('К карточке записи', 'v1:session:' + sid)], [button('К записям', 'v2:live')]]
    reply(f'№{sid[:8]} · {text}', keyboard(rows))


def live_callback(s, user, parts, reply):
    from app.telegram_ui import page_number
    if len(parts) < 2 or parts[0] != 'v2':
        return False
    op = parts[1]
    if op in {'live', 'livedone'} and len(parts) in (2, 3):
        reply(*home(s, user, page_number(parts[2]) if len(parts) == 3 else 0, op == 'livedone'))
    elif op == 'liveconnect' and len(parts) == 2:
        _connect(s, user, reply)
    elif op == 'livewatch' and len(parts) == 3:
        _connect(s, user, reply, parts[2])
    elif op == 'livecancel' and len(parts) == 3:
        event = _subscription(s, user)
        if not event or str(event.id) != parts[2]:
            raise ValueError('stale')
        event.status = 'cancelled'
        reply(*home(s, user))
    elif op in {'liveverify', 'liveimport'} and len(parts) == 3:
        _verify(s, user, op, str(UUID(parts[2])), reply)
    else:
        return False
    return True
