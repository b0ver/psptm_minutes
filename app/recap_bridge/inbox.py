"""Private metadata for the gateway. Existing uploads and fingerprints stay intact."""
from datetime import datetime, timedelta, timezone
import hashlib
import time

from .core import Rejected

MSK = timezone(timedelta(hours=3))


def label(row):
    name = 'Загрузка ' + row['import_id'][:6]
    if row['created']:
        stamp = datetime.fromtimestamp(row['created'], MSK).strftime('%d.%m %H:%M')
        size = f"{row['size'] / 1048576:.1f} МБ" if row['size'] >= 1048576 else f"{(row['size'] + 1023) // 1024} КБ"
        name = f"{row['import_id'][:6]} · {stamp} · {row['suffix'][1:].upper()} · {size}"
    return name


class Inbox:
    """The configured owner is the only recipient, including after a restart."""

    def __init__(self, bridge):
        self.bridge = bridge
        self.owner = bridge.owner
        with bridge._registry() as con:
            columns = {row['name'] for row in con.execute('PRAGMA table_info(uploads)')}
            if not {'import_id', 'owner', 'fingerprint', 'meeting_id', 'terminal'} <= columns:
                raise Rejected('unsupported_registry')
            con.executescript("""
                CREATE TABLE IF NOT EXISTS recap_ui_uploads (
                    import_id TEXT PRIMARY KEY, digest TEXT NOT NULL, suffix TEXT NOT NULL,
                    size INTEGER NOT NULL, created INTEGER NOT NULL DEFAULT (unixepoch()),
                    status TEXT NOT NULL DEFAULT 'queued', delivery TEXT NOT NULL DEFAULT 'pending');
                CREATE INDEX IF NOT EXISTS recap_ui_digest ON recap_ui_uploads(digest);
                CREATE TABLE IF NOT EXISTS recap_ui_choices (
                    import_id TEXT NOT NULL, template TEXT NOT NULL,
                    PRIMARY KEY (import_id, template));
            """)

    _select = """SELECT u.import_id, u.meeting_id, i.suffix, i.size, i.created,
                        i.delivery, i.status FROM uploads u
                 LEFT JOIN recap_ui_uploads i ON i.import_id=u.import_id
                 WHERE u.owner=? """

    def rows(self, where='', params=()):
        with self.bridge._registry() as con:
            return con.execute(self._select + where, (self.owner, *params)).fetchall()

    def get(self, sid):
        rows = self.rows('AND u.import_id=?', (sid,))
        if not rows:
            raise Rejected('unknown_upload')
        return rows[0]

    def recent(self, page):
        return self.rows('ORDER BY u.rowid DESC LIMIT 6 OFFSET ?', (page * 5,))

    def submit(self, update, key, suffix, data):
        """Keep Telegram key conflict checks. Coalesce identical bytes under a new key."""
        self.bridge._authorize(update)
        sid = self.bridge._uuid(key)
        digest = hashlib.sha256(data).hexdigest()
        prior = self.rows('AND u.import_id=?', (sid,))
        if not prior:
            same = self.rows('AND i.digest=? LIMIT 1', (digest,))
            if same:
                return same[0], True
            if self.rows('AND i.import_id IS NULL LIMIT 1'):
                try:
                    old = self.bridge.backend.duplicate(digest)
                except Exception:
                    raise Rejected('shared_queue_unavailable') from None
                if old:
                    return self.get(old), True
        # Atomically opt new uploads into delivery before any external side effect.
        # Pre-upgrade registry rows are always manual, even on duplicate submission.
        def register(con):
            con.execute("""INSERT INTO recap_ui_uploads (import_id, digest, suffix, size)
                           VALUES (?, ?, ?, ?)""", (sid, digest, suffix, len(data)))

        self.bridge.submit(update, key, suffix, data, on_register=register)
        if prior and prior[0]['delivery'] == 'receipt_stale':
            self.move(sid, 'receipt_stale', 'pending')
        return self.get(sid), bool(prior)

    def reports(self, sid=None):
        with self.bridge._registry() as con:
            query = """SELECT c.template, count(*) FROM recap_ui_choices c
                       JOIN uploads u ON u.import_id=c.import_id WHERE u.owner=?"""
            params = [self.owner]
            if sid:
                query += ' AND u.import_id=?'
                params.append(sid)
            return dict(con.execute(query + ' GROUP BY c.template', params).fetchall())

    def request(self, sid, name):
        row = self.get(sid)
        if not row['meeting_id']:
            raise Rejected('unknown_upload')
        if name in self.reports(sid):
            return self.read(sid, name).status
        try:
            status = self.bridge.backend.request(row['meeting_id'], name)
        except Exception:
            raise Rejected('report_unavailable') from None
        with self.bridge._registry() as con:
            con.execute('INSERT OR IGNORE INTO recap_ui_choices VALUES (?, ?)', (sid, name))
        return status

    def read(self, sid, name='tldr'):
        row = self.get(sid)
        if not row['meeting_id']:
            try:
                mid = self.bridge.backend.receipt(sid)
            except Exception:
                raise Rejected('report_unavailable') from None
            if mid:
                with self.bridge._registry() as con:
                    con.execute("""UPDATE uploads SET meeting_id=?
                                   WHERE owner=? AND import_id=? AND meeting_id IS NULL""",
                                (mid, self.owner, sid))
        result = self.bridge._result(sid, name)
        if name == 'tldr':
            with self.bridge._registry() as con:
                con.execute('UPDATE recap_ui_uploads SET status=? WHERE import_id=?',
                            (result.status, sid))
        return result

    def pending(self):
        # A rejected Telegram send keeps its resume point and deadline in the
        # existing UI state. Never turn ambiguous *_claimed sends into retries.
        delayed = self.rows("AND (i.delivery GLOB 'pending:*' OR i.delivery GLOB 'brief_sent:*')")
        for row in delayed:
            stage, _, deadline = row['delivery'].partition(':')
            if deadline.isascii() and deadline.isdecimal() and len(deadline) <= 18 and int(deadline) <= time.time():
                self.move(row['import_id'], row['delivery'], stage)
        return self.rows("""AND i.delivery IN ('pending', 'brief_sent')
                            ORDER BY i.created LIMIT 5""")

    def move(self, sid, expected, target):
        with self.bridge._registry() as con:
            return con.execute("""UPDATE recap_ui_uploads SET delivery=?
                WHERE import_id=? AND delivery=?
                AND EXISTS (SELECT 1 FROM uploads WHERE import_id=? AND owner=?)""",
                (target, sid, expected, sid, self.owner)).rowcount == 1
