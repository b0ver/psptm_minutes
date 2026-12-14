"""Second-bot intake only: no Minutes DB credentials and no GPU/model workers."""
import fcntl
import logging
import os
from pathlib import Path,PurePosixPath
import sqlite3
import time
from uuid import UUID
import httpx
from .core import Principal,Rejected,MAX_BYTES
from .http_port import MinutesPort,QueuedBridge
from .inbox import Inbox
from .menu import BACK, STALE, callback, deliver_pending, message, send


ERRORS = {
    'invalid_media': 'Пришлите аудиофайл до 20 МБ в формате WAV, MP3, M4A, MP4, OGG, FLAC или WEBM.',
    'in_flight': 'Сначала дождитесь итога предыдущей загрузки.',
    'submission_uncertain': 'Прием не подтвержден. Откройте загрузку и проверьте статус.',
    'payload_conflict': 'Данные файла изменились. Новый импорт не создан.',
    'shared_queue_unavailable': 'Очередь временно недоступна. Файл не принят.',
    'unknown_upload': STALE,
    'stale_button': STALE,
    'report_unavailable': 'Не удалось получить отчет. Проверьте статус позже.',
}


def principal(update, owner):
    query = update.get('callback_query')
    msg = (query if query is not None else update).get('message') or {}
    sender = (query if query is not None else msg).get('from') or {}
    actor = str(sender.get('id', ''))
    chat = msg.get('chat') or {}
    return Principal('recap', actor,
                     chat.get('type') == 'private' and str(chat.get('id')) == actor,
                     actor == owner and not sender.get('is_bot'))


def handle(update, owner, bridge, bot, download):
    p = principal(update, owner)
    if not (p.owner == owner == bridge.owner and p.private and p.verified):
        return
    bridge._authorize(update)
    inbox = Inbox(bridge)
    query = update.get('callback_query')
    if query is None:
        return message(inbox, bot, update, download)
    ack = {'callback_query_id': query['id']}
    try:
        callback(inbox, bot, query.get('data'))
    except Rejected as exc:
        ack['text'] = ERRORS.get(str(exc), STALE)
    try:
        bot('answerCallbackQuery', ack)
    except (httpx.HTTPError, Rejected):
        # A late acknowledgement must not replay a successful callback.
        logging.warning('recap_callback_ack_unavailable')


def main():
    logging.basicConfig(level=logging.WARNING)
    token=Path(os.environ['RECAP_TELEGRAM_TOKEN_FILE']).read_text().strip()
    key=Path(os.environ['RECAP_BRIDGE_KEY_FILE']).read_text().strip();owner=os.environ['RECAP_OWNER']
    if not token or len(key)<32 or not owner.isdigit():raise RuntimeError('recap_unconfigured')
    root=Path(os.environ.get('RECAP_REGISTRY_DIR','/registry'));root.mkdir(mode=0o700,parents=True,exist_ok=True)
    lock=(root/'poll.lock').open('a');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    namespace=UUID(os.environ['RECAP_NAMESPACE'])
    url=os.environ.get('RECAP_INGRESS_URL','http://recap-ingress:8081')
    headers = {'Authorization': 'Bearer ' + key, 'X-Recap-Owner': owner, 'X-Recap-Namespace': str(namespace)}
    with httpx.Client(base_url=url,headers=headers,timeout=120,trust_env=False,follow_redirects=False) as client, httpx.Client(timeout=35,trust_env=False,follow_redirects=False) as tg:
        port=MinutesPort(client)
        bridge=QueuedBridge(root,namespace,owner,'tldr',lambda u:principal(u,owner),None,port)
        Inbox(bridge)  # Reject incompatible legacy schemas before polling for updates.
        def bot(method,payload,document=None):
            endpoint='https://api.telegram.org/bot'+token+'/'+method
            if document is None:r=tg.post(endpoint,json=payload)
            else:r=tg.post(endpoint,data=payload,files={'document':('recap.md',document.encode(),'text/markdown')})
            r.raise_for_status();value=r.json()
            if value.get('ok') is not True:raise Rejected('telegram_unavailable')
            return value['result']
        def download(file_id):
            path=bot('getFile',{'file_id':file_id})['file_path'];parts=PurePosixPath(path)
            if parts.is_absolute() or '..' in parts.parts or ':' in path or '?' in path:raise Rejected('invalid_media_path')
            data=bytearray()
            with tg.stream('GET','https://api.telegram.org/file/bot'+token+'/'+path) as r:
                r.raise_for_status()
                for block in r.iter_bytes(65536):
                    if len(data)+len(block)>MAX_BYTES:raise Rejected('invalid_media')
                    data.extend(block)
            return bytes(data)
        with sqlite3.connect(root/'cursor.sqlite') as db:
            db.execute('CREATE TABLE IF NOT EXISTS cursor (id INTEGER PRIMARY KEY, offset INTEGER NOT NULL)');db.commit()
            while True:
                row=db.execute('SELECT offset FROM cursor WHERE id=1').fetchone();offset=row[0] if row else 0
                try:
                    deliver_pending(bridge, bot)
                    for update in bot('getUpdates',{'offset':offset,'timeout':20,'allowed_updates':['message','callback_query']}):
                        try:
                            handle(update, owner, bridge, bot, download)
                        except Rejected as exc:
                            p = principal(update, owner)
                            if p.private and p.verified:
                                send(bot, owner, ERRORS.get(str(exc), 'Запрос не завершен. Откройте /files.'), [BACK])
                        except (httpx.HTTPError, KeyError, ValueError):
                            # Do not replay an ambiguous document or summary delivery.
                            # Only media can be safely retried using its existing UUID.
                            msg = update.get('message') or {}
                            if msg.get('document') or msg.get('audio'):
                                raise
                            logging.warning('recap_update_unavailable')
                        db.execute('INSERT INTO cursor VALUES(1,?) ON CONFLICT(id) DO UPDATE SET offset=excluded.offset',(update['update_id']+1,));db.commit()
                except (httpx.HTTPError,ValueError,KeyError,Rejected):
                    logging.warning('recap_transport_unavailable');time.sleep(5)


if __name__=='__main__':main()
