"""Private Recap screens. Callbacks address receipts, never media or import endpoints."""
from contextlib import contextmanager
import logging
import math
from pathlib import Path
import time
from uuid import UUID

import httpx

from app.telegram_reports import brief, report_names, suggestions
from .core import MAX_BYTES, MEDIA, Rejected
from .inbox import Inbox, label

STATUS = {
    'queued': 'В очереди',
    'processing': 'Готовим итог',
    'ready': 'Итог готов',
    'failed': 'Не удалось подготовить итог',
    'submission_uncertain': 'Прием файла не подтвержден',
}
BACK = ('Мои загрузки', 'rc2:list:0')
STALE = 'Кнопка устарела. Откройте /files.'


def send(bot, owner, text, buttons=()):
    payload = {'chat_id': owner, 'text': text, 'link_preview_options': {'is_disabled': True}}
    if buttons:
        payload['reply_markup'] = {'inline_keyboard': [
            [{'text': title, 'callback_data': data}] for title, data in buttons]}
    bot('sendMessage', payload)


def uploads(inbox, bot, page=0):
    rows = inbox.recent(page)
    buttons = []
    for row in rows[:5]:
        status = STATUS.get(row['status'], 'Проверить')
        buttons.append((f'{label(row)} · {status}', 'rc2:file:' + row['import_id']))
    if page:
        buttons.append(('Назад', f'rc2:list:{page - 1}'))
    if len(rows) > 5:
        buttons.append(('Далее', f'rc2:list:{page + 1}'))
    send(bot, inbox.owner, 'Мои загрузки · Recap\nВидно только вам. Время МСК.\n\n'
         'Пришлите аудиофайл до 20 МБ. Загрузка не занимает место для живой встречи. '
         'Для Телемоста используйте СветЛановну.\n\n'
         'Краткий итог придет в этот чат. Если сообщение не пришло, откройте загрузку.', buttons)


def choices(inbox, bot, row, *, page=None):
    names = report_names()
    sid = row['import_id']
    ids = list(names)[page * 6:page * 6 + 6] if page is not None else suggestions(inbox.reports())
    buttons = [(names[k], f'rc2:ask:{sid}:{k}') for k in ids]
    if page is None:
        buttons.append(('Все отчеты', f'rc2:all:{sid}:0'))
    else:
        if page:
            buttons.append(('Назад', f'rc2:all:{sid}:{page - 1}'))
        if (page + 1) * 6 < len(names):
            buttons.append(('Далее', f'rc2:all:{sid}:{page + 1}'))
    buttons += [('Скачать итог · Markdown', f'rc2:doc:{sid}:tldr'),
                ('К файлу', 'rc2:file:' + sid), BACK]
    send(bot, inbox.owner, f"{label(row)}\nКакой отчет подготовить?\n"
         'Отчеты остаются черновиками. Поручения утверждает человек.', buttons)


@contextmanager
def _send_stage(inbox, sid, claimed, stage):
    """Only an explicit Telegram rejection allows automatic retry of this leg."""
    try:
        yield
    except httpx.HTTPStatusError as exc:
        if claimed and exc.response.status_code == 429:
            try:
                delay = exc.response.json()['parameters']['retry_after']
            except (ValueError, KeyError, TypeError):
                delay = None
            if type(delay) is not int or delay < 1:
                delay = 30
            resume = 'pending' if stage == 'brief_claimed' else 'brief_sent'
            inbox.move(sid, stage, f'{resume}:{math.ceil(time.time()) + delay}')
        raise


def show(inbox, bot, row, *, automatic=False, open_summary=False):
    sid, state = row['import_id'], row['delivery']
    summary = inbox.read(sid)
    if state == 'receipt_stale' and summary.status in ('queued', 'processing'):
        inbox.move(sid, state, 'pending')
        state = 'pending'
    if summary.status == 'ready' and (automatic or open_summary):
        # Telegram sendMessage has no idempotency key. Claim each leg BEFORE
        # sending. Never automatically repeat an ambiguous dispatch.
        if state == 'pending' or not automatic:
            claimed = inbox.move(sid, state, 'brief_claimed') if state else False
            if automatic and not claimed:
                return
            with _send_stage(inbox, sid, claimed, 'brief_claimed'):
                send(bot, inbox.owner, brief(summary.content) + '\n\n' + label(row))
            if claimed:
                inbox.move(sid, 'brief_claimed', 'brief_sent')
                state = 'brief_sent'
        claimed = inbox.move(sid, state, 'options_claimed') if state else False
        if automatic and not claimed:
            return
        with _send_stage(inbox, sid, claimed, 'options_claimed'):
            choices(inbox, bot, row)
        if claimed:
            inbox.move(sid, 'options_claimed', 'done')
        return
    if automatic and (summary.status != 'failed' or not inbox.move(sid, state, 'failed')):
        return
    buttons = []
    text = label(row) + ' · Только вы\n' + STATUS[summary.status] + '.'
    if summary.status == 'ready':
        buttons.append(('Открыть итог', 'rc2:open:' + sid))
        names = report_names()
        for name in inbox.reports(sid):
            if name in names:
                buttons.append((names[name], f'rc2:get:{sid}:{name}'))
    elif summary.status == 'submission_uncertain':
        text += ' Проверка не создает повторный импорт. Если статус не изменится, пришлите тот же файл.'
    elif summary.status in ('queued', 'processing') and state == 'pending':
        text += ' Сообщим о готовности здесь.'
    buttons.extend([('Обновить статус', 'rc2:file:' + sid), BACK])
    send(bot, inbox.owner, text, buttons)


def deliver_pending(bridge, bot):
    inbox = Inbox(bridge)
    for row in inbox.pending():
        try:
            # A missing receipt is never evidence that the file was rejected.
            # Stop automatic probes after 15 min. Keep both UUID and queue gate.
            if not row['meeting_id'] and time.time() - row['created'] > 900:
                if inbox.move(row['import_id'], 'pending', 'receipt_stale'):
                    send(bot, inbox.owner, 'Прием файла не подтвержден. Проверьте загрузку вручную.',
                         [('Проверить статус', 'rc2:file:' + row['import_id']), BACK])
                continue
            show(inbox, bot, row, automatic=True)
        except (httpx.HTTPError, Rejected, ValueError, KeyError):
            logging.warning('recap_delivery_unavailable')


def report(inbox, bot, sid, op, name):
    names = report_names()
    if name not in names and not (op == 'doc' and name == 'tldr'):
        raise Rejected('stale_button')
    if op != 'ask' and name != 'tldr' and name not in inbox.reports(sid):
        raise Rejected('stale_button')
    if op == 'ask':
        status = inbox.request(sid, name)
    else:
        section = inbox.read(sid, name)
        status = section.status
        if op == 'doc' and status == 'ready':
            bot('sendDocument', {'chat_id': inbox.owner, 'caption': 'Черновик · ' +
                names.get(name, 'Краткий итог')}, section.content)
            return
    text = names.get(name, 'Краткий итог') + ' · Черновик\n'
    buttons = []
    if status == 'ready':
        text += 'Отчет готов.'
        buttons.append(('Скачать Markdown', f'rc2:doc:{sid}:{name}'))
    elif status == 'failed':
        text += 'Не удалось подготовить отчет. Повторный запуск не выполнялся.'
    else:
        text += 'Отчет в очереди или готовится.'
        buttons.append(('Обновить статус', f'rc2:get:{sid}:{name}'))
    send(bot, inbox.owner, text, buttons + [('К файлу', 'rc2:file:' + sid), BACK])


def callback(inbox, bot, data):
    if not isinstance(data, str) or len(data.encode()) > 64 or not data.startswith('rc2:'):
        raise Rejected('stale_button')
    parts = data.split(':')
    if len(parts) not in (3, 4):
        raise Rejected('stale_button')
    op, sid = parts[1:3]
    if op == 'list' and len(parts) == 3 and sid.isascii() and sid.isdecimal() and len(sid) <= 6:
        return uploads(inbox, bot, int(sid))
    try:
        if str(UUID(sid)) != sid:
            raise ValueError()
    except ValueError:
        raise Rejected('stale_button') from None
    row = inbox.get(sid)
    if len(parts) == 3:
        if op in ('open', 'file'):
            return show(inbox, bot, row, open_summary=op == 'open')
    if len(parts) == 4 and op == 'all':
        if parts[3] in {str(n) for n in range((len(report_names()) + 5) // 6)} and inbox.read(sid).status == 'ready':
            return choices(inbox, bot, row, page=int(parts[3]))
    if len(parts) == 4 and op in ('ask', 'get', 'doc'):
        return report(inbox, bot, sid, op, parts[3])
    raise Rejected('stale_button')


def message(inbox, bot, update, download):
    msg = update['message']
    text = (msg.get('text') or '').strip()
    if text.startswith('/result '):
        sid = inbox.bridge._uuid(text.split(maxsplit=1)[1])
        return show(inbox, bot, inbox.get(sid), open_summary=True)
    media = msg.get('document') or msg.get('audio')
    if not media:
        return uploads(inbox, bot)
    size = media.get('file_size')
    suffix = Path(media.get('file_name', '')).suffix.lower()
    if type(size) is not int or not 0 < size <= MAX_BYTES or suffix not in MEDIA:
        raise Rejected('invalid_media')
    row, duplicate = inbox.submit(update, media['file_unique_id'], suffix, download(media['file_id']))
    if not row['meeting_id']:
        text = 'Прием файла не подтвержден. Проверьте статус загрузки.'
    elif duplicate:
        text = 'Этот файл уже принят. Повторной обработки не будет.'
    else:
        text = 'Файл принят в общую очередь. Краткий итог придет в этот чат.'
    send(bot, inbox.owner, text + '\n' + label(row),
         [('Открыть загрузку', 'rc2:file:' + row['import_id']), BACK])
