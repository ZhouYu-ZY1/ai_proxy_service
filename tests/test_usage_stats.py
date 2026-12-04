import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from core import storage


class UsageStatsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.enterContext(patch.multiple(
            storage, DATA_DIR=root, DATABASE_PATH=root / 'test.db',
            CONFIG_JSON_PATH=root / 'config.json', USAGE_JSON_PATH=root / 'usage.json',
        ))
        storage.initialize_storage()

    def record_audit(self, timestamp, tokens, key='general', status=200, legacy=False):
        with patch.object(storage, '_utc_now_iso', return_value=timestamp):
            storage.record_request_audit(
                request_id=timestamp, model='test-model', status_code=status,
                total_latency_ms=10, access_key_id=key,
                **({'token_count': tokens} if legacy else {'total_tokens': tokens}),
            )

    def save_legacy_usage(self):
        with closing(sqlite3.connect(storage.DATABASE_PATH)) as connection:
            storage._save_usage_snapshot(connection, {
                'started_at': '2026-06-08T00:00:00+00:00',
                'updated_at': '2026-12-04T02:00:00+00:00',
                'total_requests': 80000, 'total_tokens': 10000000000,
                'daily': {
                    '2026-06-08': {'requests': 10, 'tokens': 1000},
                    '2026-12-04': {'requests': 555, 'tokens': 70000000},
                },
            })
            connection.commit()

    def test_all_today_equals_key_breakdown_even_when_legacy_counters_differ(self):
        self.save_legacy_usage()
        for key, tokens, status, legacy in [
            ('general', 90000000, 200, False),
            ('', 100, 200, True),
            ('dedicated', 200, 200, False),
            ('deleted-key', 300, 503, False),
            ('unauthenticated', 0, 401, False),
        ]:
            self.record_audit('2026-12-04T03:00:00+00:00', tokens, key, status, legacy)

        stats = storage.load_usage_stats('2026-12-04', 'all', 480)
        parts = [storage.load_usage_stats('2026-12-04', key, 480)
                 for key in ('general', 'dedicated', 'deleted-key', 'unauthenticated')]
        self.assertEqual(stats['today_tokens'], 90000600)
        self.assertEqual(stats['today_tokens'], sum(part['today_tokens'] for part in parts))
        self.assertEqual(stats['today_requests'], 5)
        self.assertEqual(stats['today_requests'], sum(part['today_requests'] for part in parts))
        self.assertEqual(stats['daily']['2026-12-04'], {'requests': 5, 'tokens': 90000600})
        self.assertEqual((stats['total_requests'], stats['total_tokens']), (80000, 10000000000))
        self.assertEqual(stats['daily']['2026-06-08'], {'requests': 10, 'tokens': 1000})
        self.assertEqual(stats['started_at'], '2026-06-08T00:00:00+00:00')
        self.assertEqual(stats['updated_at'], '2026-12-04T03:00:00+00:00')
        with closing(sqlite3.connect(storage.DATABASE_PATH)) as connection:
            self.assertEqual(connection.execute(
                "SELECT request_count, token_count FROM usage_daily WHERE usage_date = '2026-12-04'",
            ).fetchone(), (555, 70000000))

    def test_all_and_general_use_same_local_midnight_boundaries(self):
        self.save_legacy_usage()
        for offset, before, start, end in [
            (480, '2026-12-03T15:59:59+00:00', '2026-12-03T16:00:00+00:00', '2026-12-04T16:00:00+00:00'),
            (-300, '2026-12-04T04:59:59+00:00', '2026-12-04T05:00:00+00:00', '2026-12-05T05:00:00+00:00'),
            (330, '2026-12-03T18:29:59+00:00', '2026-12-03T18:30:00+00:00', '2026-12-04T18:30:00+00:00'),
        ]:
            with self.subTest(offset=offset):
                with closing(sqlite3.connect(storage.DATABASE_PATH)) as connection:
                    connection.execute('DELETE FROM request_audit')
                    connection.commit()
                for timestamp, tokens in [(before, 10), (start, 20), (end, 30)]:
                    self.record_audit(timestamp, tokens)
                for key in ('all', 'general'):
                    stats = storage.load_usage_stats('2026-12-04', key, offset)
                    self.assertEqual((stats['today_requests'], stats['today_tokens']), (1, 20))
                    self.assertEqual(stats['daily']['2026-12-04'], {'requests': 1, 'tokens': 20})

    def test_audit_only_storage_still_has_today_and_cumulative_usage(self):
        self.record_audit('2026-12-03T20:00:00+00:00', 90000000)
        stats = storage.load_usage_stats('2026-12-04', 'all', 480)
        self.assertEqual((stats['total_requests'], stats['total_tokens']), (1, 90000000))
        self.assertEqual((stats['today_requests'], stats['today_tokens']), (1, 90000000))

    def test_missing_today_audit_does_not_reuse_legacy_utc_day(self):
        self.save_legacy_usage()
        stats = storage.load_usage_stats('2026-12-04', 'all', 480)
        self.assertEqual((stats['today_requests'], stats['today_tokens']), (0, 0))
        self.assertEqual(stats['daily']['2026-12-04'], {'requests': 0, 'tokens': 0})
        self.assertEqual((stats['total_requests'], stats['total_tokens']), (80000, 10000000000))

    def test_empty_storage_returns_zero_for_every_scope(self):
        for key in ('all', 'general', 'missing-key'):
            with self.subTest(key=key):
                stats = storage.load_usage_stats('2026-12-04', key, 480)
                self.assertEqual((stats['today_requests'], stats['today_tokens']), (0, 0))
                self.assertEqual((stats['total_requests'], stats['total_tokens']), (0, 0))
                self.assertEqual(stats['daily'], {})


if __name__ == '__main__':
    unittest.main()
