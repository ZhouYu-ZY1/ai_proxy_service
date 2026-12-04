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


class HistoryStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('PRAGMA secure_delete=ON')
            db.execute('CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, value TEXT NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, captured INTEGER NOT NULL, saved INTEGER NOT NULL, snapshot TEXT NOT NULL)')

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

    def load(self, now=None):
        now = milliseconds() if now is None else now
        with self.connect() as db:
            config = self.config(db)
            duration = self.duration(config)
            db.execute('DELETE FROM requests WHERE captured + ? <= ?', (duration, now))
            records = [{'id': row[0], 'capturedAt': row[1], 'savedAt': row[2], 'expiresAt': row[1] + duration, 'snapshot': json.loads(row[3])}
                       for row in db.execute('SELECT id,captured,saved,snapshot FROM requests ORDER BY captured DESC, saved DESC')]
        return {'config': config, 'records': records}

    def configure(self, config, now=None):
        checked = validate_config(config)
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO settings VALUES(1,?)', (json.dumps(checked),))
        return self.load(now)

    def capture(self, record, now=None, captured_at=None):
        now = milliseconds() if now is None else now
        with self.connect() as db:
            config = self.config(db)
            captured_at = now if captured_at is None else captured_at
            if not config['enabled'] or captured_at + self.duration(config) <= now:
                return
            encoded = json.dumps(record, ensure_ascii=False)
            db.execute('INSERT INTO requests VALUES(?,?,?,?) ON CONFLICT(id) DO UPDATE SET saved=excluded.saved,snapshot=excluded.snapshot',
                       (record['id'], captured_at, now, encoded))

    def find(self, request_id):
        return next((item['snapshot'] for item in self.load()['records'] if item['id'] == request_id), None)
