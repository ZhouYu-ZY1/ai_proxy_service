"""Desktop-only history; the proxy's configuration database is never modified here."""
import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

DEFAULTS = {'enabled': False, 'value': 7, 'unit': 'days'}


def milliseconds():
    return int(time.time() * 1000)


def validate_config(config):
    value = config.get('value')
    unit = config.get('unit')
    if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value or value < 1:
        raise ValueError('保留时间须为正整数。')
    if unit not in ('hours', 'days') or value * (3600000 if unit == 'hours' else 86400000) > 365 * 86400000:
        raise ValueError('保留时间最长为 365 天。')
    return {'enabled': config.get('enabled') is True, 'value': int(value), 'unit': unit}


def history_summary(record):
    fields = ('id', 'status', 'model', 'actualModel', 'tokens', 'elapsed', 'retries', 'sourceRequestId')
    result = {key: record[key] for key in fields if key in record}
    result['messages'] = [{'role': 'user', 'content': message.get('content', '')}
                          for message in record.get('messages', []) if message.get('role') == 'user'][-2:]
    return result


class HistoryStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('PRAGMA secure_delete=ON')
            db.execute('CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, value TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, captured INTEGER NOT NULL, saved INTEGER NOT NULL, snapshot TEXT NOT NULL)')
            # A separate table keeps list reads away from large snapshot overflow pages.
            db.execute('CREATE TABLE IF NOT EXISTS request_summaries (id TEXT PRIMARY KEY, summary TEXT NOT NULL)')
            for request_id, snapshot in db.execute('SELECT r.id,r.snapshot FROM requests r LEFT JOIN request_summaries s ON r.id=s.id WHERE s.id IS NULL'):
                db.execute('INSERT INTO request_summaries VALUES(?,?)',
                           (request_id, json.dumps(history_summary(json.loads(snapshot)), ensure_ascii=False)))

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path)
        try:
            with db:
                yield db
        finally:
            db.close()

    def config(self, db):
        row = db.execute('SELECT value FROM settings WHERE id=1').fetchone()
        return validate_config(json.loads(row[0])) if row else dict(DEFAULTS)

    @staticmethod
    def duration(config):
        return config['value'] * (3600000 if config['unit'] == 'hours' else 86400000)

    def load(self, now=None, *, summary=False):
        now = milliseconds() if now is None else now
        with self.connect() as db:
            config = self.config(db)
            duration = self.duration(config)
            db.execute('DELETE FROM requests WHERE captured + ? <= ?', (duration, now))
            if db.total_changes:
                db.execute('DELETE FROM request_summaries WHERE id NOT IN (SELECT id FROM requests)')
            query = ('SELECT r.id,r.captured,r.saved,s.summary FROM requests r JOIN request_summaries s ON s.id=r.id ORDER BY r.captured DESC,r.saved DESC'
                     if summary else 'SELECT id,captured,saved,snapshot FROM requests ORDER BY captured DESC,saved DESC')
            records = [{'id': row[0], 'capturedAt': row[1], 'savedAt': row[2], 'expiresAt': row[1] + duration,
                        'snapshot': json.loads(row[3]), **({'summary': True} if summary else {})}
                       for row in db.execute(query)]
        return {'config': config, 'records': records}

    def configure(self, config, now=None, *, summary=False):
        checked = validate_config(config)
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO settings VALUES(1,?)', (json.dumps(checked),))
        return self.load(now, summary=summary)

    def capture(self, record, now=None, captured_at=None):
        now = milliseconds() if now is None else now
        with self.connect() as db:
            config = self.config(db)
            captured_at = now if captured_at is None else captured_at
            if not config['enabled'] or captured_at + self.duration(config) <= now:
                return
            encoded = json.dumps(record, ensure_ascii=False)
            summary = json.dumps(history_summary(record), ensure_ascii=False)
            db.execute('INSERT INTO requests(id,captured,saved,snapshot) VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET saved=excluded.saved,snapshot=excluded.snapshot',
                       (record['id'], captured_at, now, encoded))
            db.execute('INSERT INTO request_summaries VALUES(?,?) ON CONFLICT(id) DO UPDATE SET summary=excluded.summary',
                       (record['id'], summary))

    def find(self, request_id):
        record = self.detail(request_id)
        return record['snapshot'] if record else None

    def detail(self, request_id, now=None):
        if not isinstance(request_id, str) or not request_id:
            raise ValueError('请选择要查看的历史请求。')
        now = milliseconds() if now is None else now
        with self.connect() as db:
            duration = self.duration(self.config(db))
            row = db.execute('SELECT id,captured,saved,snapshot FROM requests WHERE id=? AND captured + ? > ?',
                             (request_id, duration, now)).fetchone()
        return {'id': row[0], 'capturedAt': row[1], 'savedAt': row[2], 'expiresAt': row[1] + duration,
                'snapshot': json.loads(row[3])} if row else None

    def delete(self, request_ids):
        if not isinstance(request_ids, list) or not request_ids or any(not isinstance(value, str) or not value for value in request_ids):
            raise ValueError('请选择要删除的历史请求。')
        with self.connect() as db:
            db.executemany('DELETE FROM requests WHERE id=?', ((value,) for value in dict.fromkeys(request_ids)))
            deleted = db.total_changes
            db.executemany('DELETE FROM request_summaries WHERE id=?', ((value,) for value in dict.fromkeys(request_ids)))
            return deleted

    def clear(self):
        with self.connect() as db:
            deleted = db.execute('DELETE FROM requests').rowcount
            db.execute('DELETE FROM request_summaries')
            return deleted
