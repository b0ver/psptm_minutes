"""One-use, session-bound owner confirmations. No network inside the dialog."""
from datetime import timedelta
from uuid import UUID

from sqlalchemy import select
from app.db import (TelegramCard, TelegramCommand, RecordingImport, RecordingSupervision, now)
from app.recording_supervision import stop_requested
from app.telegram_live import PENDING_ENTRY


def _target(s, user, sid, partial):
    from app.telegram_ui import owned
    if not owned(s, user, 'session', sid):
        raise ValueError('access')
    start = s.scalar(select(TelegramCommand).where(TelegramCommand.id == sid).with_for_update())
    supervision = s.scalar(select(RecordingSupervision).where(
        RecordingSupervision.session_id == sid).with_for_update())
    card = s.scalar(select(TelegramCard).where(TelegramCard.session_id == sid).with_for_update())
    if not card or card.user_id != user or (card.snapshot or {}).get('id', sid) != sid:
        raise ValueError('access')
    if start and (start.kind != 'start' or start.user_id != user):
        raise ValueError('access')
    state = card.snapshot or {'id': sid, 'status': 'starting'}
    status = state.get('status')
    if state.get('meeting_id') or s.get(RecordingImport, sid):
        raise ValueError('imported')
    if partial:
        if (status != 'partial_saved' or state.get('recording_complete') is not False
                or state.get('_agent_issue') or state.get('_stop_uncertain')
                or s.scalar(select(TelegramCommand.id).where(
                    TelegramCommand.kind == 'import', TelegramCommand.body['session_id'].as_string() == sid))):
            raise ValueError('partial_unavailable')
        target = 'partial'
    else:
        if (status not in PENDING_ENTRY | {'joined', 'recording'}
                or (supervision and supervision.decision == 'stop') or s.scalar(select(stop_requested(sid)))):
            raise ValueError('stale')
        target = 'entry' if status in PENDING_ENTRY else 'recording'
    return card, start, state, target


def confirm(s, user, parts, d, update_id, reply):
    from app.telegram_ui import session_summary, set_dialog, button, keyboard
    if len(parts) != 3:
        raise ValueError('command')
    if parts[:2] in (['v1', 'stop'], ['v2', 'partial']):
        sid = str(UUID(parts[2]))
        _, _, state, target = _target(s, user, sid, parts[1] == 'partial')
        d = set_dialog(s, user, 'confirm_session', {'session_id': sid, 'target': target})
        d.expires_at = now() + timedelta(minutes=2)
        title, note, action = {
            'entry': ('Отменить подключение?', 'Если встреча уже началась, команда не остановит запись.',
                      'Да, отменить вход'),
            'recording': ('Завершить запись?', 'Подтвердите, что встреча закончилась. '
                          'Попробую сохранить звук и обработать сохраненное. Другие встречи продолжатся.',
                          'Завершить только'),
            'partial': ('Обработать сохраненную часть?', 'Итог будет относиться только к доступной части записи. '
                        'Пришлю его в этот чат.', 'Обработать часть'),
        }[target]
        reply(f'{title} №{sid[:8]}\n\n' + '\n'.join(session_summary(state)) + '\n\n' + note,
              keyboard([[button(f'{action} №{sid[:8]}', 'v2:confirm:' + d.revision)],
                        [button('Назад', 'v2:back:' + d.revision)]]))
        return
    if not d or d.step != 'confirm_session' or d.revision != parts[2]:
        raise ValueError('expired')
    sid, expected = d.data['session_id'], d.data['target']
    s.delete(d)
    if parts[:2] == ['v2', 'back']:
        from app.telegram_ui import owned
        from app.telegram_live import card_view
        card = s.get(TelegramCard, sid)
        if not card or card.user_id != user or not owned(s, user, 'session', sid):
            raise ValueError('access')
        reply(*card_view(s, user, card.snapshot or {'id': sid, 'status': 'starting'}))
        return
    card, start, state, target = _target(s, user, sid, expected == 'partial')
    if parts[:2] != ['v2', 'confirm'] or target != expected or now() >= d.expires_at:
        raise ValueError('changed')
    text = 'Команда принята. Дождитесь подтверждения в карточке.'
    if start and start.status == 'pending':
        start.status = 'cancelled'
    if target == 'entry' and start and start.status == 'cancelled' and start.attempts == 0:
        card.snapshot = {'id': sid, 'status': 'cancelled', 'title': start.body.get('title')}
        text = 'Подключение отменено до отправки запроса. Запись не начиналась.'
    else:
        s.add(TelegramCommand(update_id=update_id, user_id=user,
                              kind='import' if target == 'partial' else 'stop',
                              body={'session_id': sid, 'confirmed_target': target}))
    card.settled = False
    reply(text, keyboard([[button('К записям', 'v2:live')]]))
