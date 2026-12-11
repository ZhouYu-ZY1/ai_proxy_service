import copy
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from core import access_keys, config_manager, model, storage
from core.config import REQUEST_TIMEOUT


class GeminiConfigTests(unittest.TestCase):
    def test_old_maps_gain_gemini_tiers_and_passthrough_without_mutation(self):
        original = {'openai': {'high': 'gpt-target'}, 'custom': {'keep': True}}
        before = copy.deepcopy(original)
        normalized = config_manager.normalize_model_map(original)
        self.assertEqual(normalized['gemini'], {
            'low': 'gemini-2.5-flash-lite', 'medium': 'gemini-2.5-flash', 'high': 'gemini-2.5-pro',
            'other': {'mode': 'passthrough', 'model': ''},
        })
        self.assertEqual(original, before)
        self.assertEqual(normalized['custom'], original['custom'])

    def test_gemini_map_validation_rejects_malformed_sections_and_other_rules(self):
        for section in ([], 'invalid', {'other': []},
                        {'other': {'mode': 'invalid'}},
                        {'other': {'mode': 'override', 'model': ' '}},
                        {'other': {'mode': 'override', 'model': 42}}):
            with self.subTest(section=section), self.assertRaises(ValueError):
                config_manager.validate_model_map({'gemini': section})
        normalized = config_manager.validate_model_map({
            'gemini': {'high': 'native-high', 'other': {'mode': 'override', 'model': ' target '}},
        })
        self.assertEqual(normalized['gemini']['other']['model'], 'target')

    @patch('core.config_manager.load_config_data', return_value={})
    def test_initial_gemini_targets_work_without_local_config_constant(self, _load):
        section = config_manager.get_provider_model_map()['gemini']
        self.assertTrue(all(isinstance(section[tier], str) and section[tier]
                            for tier in ('low', 'medium', 'high')))
        self.assertEqual(section['other']['mode'], 'passthrough')

    @patch('core.config_manager.load_config_data')
    def test_gemini_uses_optional_local_initial_mapping(self, load):
        load.return_value = {}
        with patch('core.config.GEMINI_MODEL_MAP', {
            'gemini-low': 'local-lite', 'gemini-medium': 'local-flash', 'gemini-high': 'local-pro',
        }, create=True):
            section = config_manager.get_provider_model_map()['gemini']
        self.assertEqual([section[tier] for tier in ('low', 'medium', 'high')],
                         ['local-lite', 'local-flash', 'local-pro'])

    @patch('core.config_manager.load_config_data')
    def test_pre_gemini_provider_maps_inherit_initial_gemini_targets(self, load):
        load.return_value = {
            'providers': [{'id': 'old', 'model_map': {'openai': {'high': 'existing-target'}}}],
            'model_map': {'anthropic': {'high': 'existing-claude'}},
        }
        for provider_id in ('old', None):
            with self.subTest(provider_id=provider_id):
                self.assertTrue(config_manager.get_provider_model_map(provider_id)['gemini']['high'])

    @patch('core.config_manager.load_config_data')
    def test_provider_and_global_maps_preserve_gemini_and_timeout(self, load):
        load.return_value = {
            'model_map': {'gemini': {'high': 'global-pro'}},
            'providers': [{'id': 'a', 'base_url': 'https://a.invalid',
                           'keys': ['key-a'], 'model_map': {'gemini': {'high': 'provider-pro'}}}],
            'active_gemini_providers': [{'provider_id': 'a', 'timeout_seconds': 91,
                                         'retry_attempts': 2, 'model': 'slot-model'}],
            'active_openai_providers': [{'provider_id': 'a', 'timeout_seconds': 7}],
        }
        self.assertEqual(config_manager.get_provider_model_map('a')['gemini']['high'], 'provider-pro')
        self.assertEqual(config_manager.get_provider_model_map()['gemini']['high'], 'global-pro')
        configs = config_manager.get_active_gemini_provider_configs()
        self.assertEqual(len(configs), 1)
        self.assertEqual((configs[0]['provider_id'], configs[0]['api_key'], configs[0]['model'],
                          configs[0]['timeout_seconds'], configs[0]['retry_attempts']),
                         ('a', 'key-a', 'slot-model', 91, 2))
        self.assertEqual(config_manager.get_active_message_timeout('gemini'), 91)

    @patch('core.config_manager.load_config_data')
    def test_gemini_without_slots_does_not_reuse_legacy_protocols(self, load):
        load.return_value = {
            'providers': [{'id': 'a', 'keys': ['key-a']}],
            'active_provider': 'a',
            'active_message_providers': [{'provider_id': 'a', 'timeout_seconds': 5}],
            'active_openai_providers': [{'provider_id': 'a', 'timeout_seconds': 7}],
        }
        self.assertEqual(config_manager.get_active_gemini_provider_configs(), [])
        self.assertEqual(config_manager.get_active_message_timeout('gemini'), REQUEST_TIMEOUT)

    @patch('core.config_manager.load_config_data')
    def test_gemini_archive_sanitization_and_runtime_filter(self, load):
        data = {
            'providers': [{'id': 'gone', 'archived': True}, {'id': 'live', 'keys': ['key-live']}],
            'active_gemini_providers': [{'provider_id': 'gone'}, {'provider_id': 'live'},
                                        {'provider_id': 'missing'}],
        }
        load.return_value = data
        self.assertEqual([c['provider_id'] for c in config_manager.get_active_gemini_provider_configs()], ['live'])
        config_manager.sanitize_archived_provider_references(data)
        self.assertEqual(data['active_gemini_providers'], [{'provider_id': 'live'}])


class GeminiBodyTests(unittest.TestCase):
    def setUp(self):
        self.mapping = {'gemini': {
            'low': 'native-lite', 'medium': 'native-flash', 'high': 'native-pro',
            'other': {'mode': 'passthrough', 'model': ''},
        }}
        self.get_map = self.enterContext(patch('core.model.get_provider_model_map', return_value=self.mapping))
        self.body = {
            'contents': [{'role': 'user', 'parts': [
                {'text': 'Describe this'}, {'inlineData': {'mimeType': 'image/png', 'data': 'aGVsbG8='}},
                {'fileData': {'mimeType': 'image/jpeg', 'fileUri': 'gs://bucket/photo.jpg'}},
                {'functionResponse': {'name': 'weather', 'response': {'temperature': 21}}},
            ]}],
            'systemInstruction': {'parts': [{'text': 'Native system instruction'}]},
            'tools': [{'functionDeclarations': [{'name': 'weather', 'parameters': {'type': 'OBJECT'}}]}],
            'toolConfig': {'functionCallingConfig': {'mode': 'AUTO'}},
            'generationConfig': {'temperature': 0.5},
            'safetySettings': [{'category': 'HARM_CATEGORY_HARASSMENT', 'threshold': 'BLOCK_ONLY_HIGH'}],
            'cachedContent': 'cachedContents/native',
        }

    def test_native_payload_is_preserved_and_path_alias_resolves(self):
        for tier, target in (('low', 'native-lite'), ('medium', 'native-flash'), ('high', 'native-pro')):
            with self.subTest(tier=tier):
                before = copy.deepcopy(self.body)
                payload, actual = model.prepare_gemini_body(self.body, f'gemini-{tier}', provider={'id': 'a'})
                self.assertEqual(actual, target)
                self.assertEqual(payload, before)
                self.assertIsNot(payload, self.body)
                self.assertNotIn('model', payload)
                self.assertEqual(self.body, before)
        self.get_map.assert_called_with('a')

    def test_other_models_passthrough_or_override_and_slot_wins(self):
        _, target = model.prepare_gemini_body(self.body, 'gemini-custom', provider={'id': 'a'})
        self.assertEqual(target, 'gemini-custom')
        self.mapping['gemini']['other'] = {'mode': 'override', 'model': 'fallback-model'}
        for request, override, expected in (
            ('gemini-custom', None, 'fallback-model'),
            ('gemini-high', None, 'native-pro'),
            ('gemini-high', 'pinned-model', 'pinned-model'),
        ):
            with self.subTest(request=request, override=override):
                payload, target = model.prepare_gemini_body(self.body, request, provider={'id': 'a'}, override_model=override)
                self.assertEqual(target, expected)
                self.assertEqual(payload, self.body)

    def test_missing_resolved_model_is_rejected(self):
        self.mapping['gemini']['high'] = ''
        with self.assertRaisesRegex(ValueError, 'Gemini'):
            model.prepare_gemini_body(self.body, 'gemini-high', provider={'id': 'a'})


class GeminiStorageTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.enterContext(patch.multiple(storage, DATA_DIR=root, DATABASE_PATH=root / 'test.db',
                                       CONFIG_JSON_PATH=root / 'config.json', USAGE_JSON_PATH=root / 'usage.json'))
        self.config = {
            'providers': [{'id': pid, 'name': pid, 'base_url': f'https://{pid}.invalid',
                           'keys': [f'{pid}-first', f'{pid}-pinned'],
                           'model_map': {'gemini': {'low': f'{pid}-lite', 'medium': f'{pid}-flash',
                                                     'high': f'{pid}-pro'}}}
                          for pid in ('a', 'b')],
            'active_gemini_providers': [{'provider_id': 'a', 'retry_attempts': 2, 'timeout_seconds': 37}],
            'active_openai_providers': [{'provider_id': 'b'}],
        }
        storage.save_config(self.config)

    def create_key(self, **fields):
        return access_keys.write_access_key({'name': 'Gemini client', 'key': 'client-gemini-test', **fields}, 'general')

    def test_gemini_slots_round_trip_through_active_slots_table(self):
        loaded = storage.load_config()
        self.assertEqual(loaded['active_gemini_providers'],
                         [{**self.config['active_gemini_providers'][0], 'model': ''}])
        self.assertEqual(loaded['providers'][0]['model_map'], self.config['providers'][0]['model_map'])
        with closing(sqlite3.connect(storage.DATABASE_PATH)) as connection:
            slot = connection.execute("SELECT provider_id, timeout_seconds FROM active_slots WHERE slot_kind='gemini'").fetchone()
            self.assertEqual(slot, ('a', 37))
            self.assertIsNone(connection.execute("SELECT 1 FROM app_settings WHERE key='active_gemini_providers'").fetchone())

    def test_access_key_create_update_and_public_serialization_include_gemini(self):
        item = self.create_key(gemini=[{'provider_id': 'a', 'model_mode': 'fixed', 'model': 'native-fixed'}])
        self.assertEqual(item['gemini'][0]['model'], 'native-fixed')
        self.assertNotIn('key_hash', item)
        self.assertNotIn('encrypted_key', item)
        saved = storage.find_access_key(key_id=item['id'])
        self.assertEqual(saved['gemini'], item['gemini'])
        updated = access_keys.write_access_key({'name': 'Updated'}, 'general', item['id'])
        self.assertEqual(updated['gemini'], item['gemini'])
        cleared = access_keys.write_access_key({'gemini': []}, 'general', item['id'])
        self.assertEqual(cleared['gemini'], [])
        self.assertEqual(storage.load_access_keys()[0]['gemini'], [])

    def test_gemini_slots_use_pinned_keys_timeouts_and_fixed_models(self):
        self.assertIn('gemini', access_keys.PROTOCOLS)
        item = self.create_key(gemini=[
            {'provider_id': 'a', 'provider_key_id': access_keys.hash_key('a-pinned'),
             'model_mode': 'fixed', 'model': 'fixed-pro', 'retry_attempts': 2, 'timeout_seconds': 83},
            {'provider_id': 'b', 'model_mode': 'provider'},
        ])
        configs = access_keys.resolve_provider_configs(item, 'gemini')
        self.assertEqual([c['provider_id'] for c in configs], ['a', 'b'])
        self.assertEqual((configs[0]['api_key'], configs[0]['model'], configs[0]['timeout_seconds'],
                          configs[0]['retry_attempts'], configs[0]['key_pinned']),
                         ('a-pinned', 'fixed-pro', 83, 2, True))
        self.assertEqual(configs[1]['model'], '')

    def test_legacy_access_key_without_gemini_is_forbidden_without_fallback(self):
        item = self.create_key(openai=[{'provider_id': 'a'}])
        item.pop('gemini', None)
        with self.assertRaises(HTTPException) as raised:
            access_keys.resolve_provider_configs(item, 'gemini')
        self.assertEqual(raised.exception.status_code, 403)
        self.assertEqual(access_keys.public_access_key(item)['gemini'], [])

    def test_gemini_slot_validation_applies_existing_permission_rules(self):
        for slots in ({}, [{'provider_id': 'missing'}], [{'provider_id': 'a'}] * 3,
                      [{'provider_id': 'a', 'model_mode': 'fixed', 'model': ''}],
                      [{'provider_id': 'a', 'timeout_seconds': True}],
                      [{'provider_id': 'a', 'provider_key_id': access_keys.hash_key('b-first')}]):
            with self.subTest(slots=slots), self.assertRaises(HTTPException) as raised:
                self.create_key(gemini=slots)
            self.assertEqual(raised.exception.status_code, 422)

    def test_archived_gemini_provider_and_removed_pin_never_fall_back(self):
        item = self.create_key(gemini=[{'provider_id': 'a', 'provider_key_id': access_keys.hash_key('a-pinned')}])
        self.config['providers'][0]['keys'] = ['a-first']
        storage.save_config(self.config)
        with self.assertRaises(HTTPException) as raised:
            access_keys.resolve_provider_configs(item, 'gemini')
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(access_keys.public_access_key(item)['invalid_provider_keys'], ['a'])
        self.config['providers'][0]['archived'] = True
        storage.save_config(self.config)
        self.assertEqual(access_keys.public_access_key(item)['invalid_providers'], ['a'])
        with self.assertRaises(HTTPException) as raised:
            access_keys.resolve_provider_configs(item, 'gemini')
        self.assertEqual(raised.exception.status_code, 503)

    def test_protocol_model_list_keeps_openai_contract_and_scopes_gemini(self):
        item = self.create_key(openai=[{'provider_id': 'b', 'model_mode': 'fixed', 'model': 'openai-fixed'}],
                               gemini=[{'provider_id': 'a'}])
        legacy = access_keys.models_for_access_key(item)
        self.assertIn('openai-fixed', [entry['id'] for entry in legacy])
        self.assertNotIn('gemini-high', [entry['id'] for entry in legacy])
        native = access_keys.models_for_access_key(item, protocol='gemini')
        self.assertEqual([entry['id'] for entry in native],
                         ['gemini-low', 'gemini-medium', 'gemini-high', 'a-lite', 'a-flash', 'a-pro'])
        self.assertTrue(all(set(entry) == {'id', 'object', 'owned_by'} and entry['object'] == 'model'
                            for entry in native))
        self.assertEqual(access_keys.models_for_access_key({'openai': [], 'anthropic': []}, protocol='gemini'), [])

    def test_old_database_gets_idempotent_gemini_column_without_changing_key(self):
        item = self.create_key(openai=[{'provider_id': 'b'}])
        before = storage.find_access_key(key_id=item['id'])
        with closing(sqlite3.connect(storage.DATABASE_PATH)) as connection:
            columns = {row[1] for row in connection.execute('PRAGMA table_info(access_keys)')}
            if 'gemini_json' in columns:
                connection.execute('ALTER TABLE access_keys DROP COLUMN gemini_json')
            connection.execute("UPDATE schema_metadata SET value='5' WHERE key='schema_version'")
            connection.commit()
        storage.initialize_storage()
        storage.initialize_storage()
        upgraded = storage.find_access_key(key_id=item['id'])
        self.assertEqual(upgraded['gemini'], [])
        for field in ('id', 'key_hash', 'encrypted_key', 'openai', 'anthropic'):
            self.assertEqual(upgraded[field], before[field])
        self.assertEqual(access_keys.read_access_key_secret(item['id']), 'client-gemini-test')
        with closing(sqlite3.connect(storage.DATABASE_PATH)) as connection:
            self.assertEqual(connection.execute('SELECT gemini_json FROM access_keys').fetchone()[0], '[]')

    def test_concurrent_gemini_schema_upgrade_rechecks_columns_under_lock(self):
        with closing(sqlite3.connect(storage.DATABASE_PATH)) as connection:
            columns = {row[1] for row in connection.execute('PRAGMA table_info(access_keys)')}
            if 'gemini_json' in columns:
                connection.execute('ALTER TABLE access_keys DROP COLUMN gemini_json')
            connection.commit()
        barrier = threading.Barrier(2)

        class ConcurrentConnection(sqlite3.Connection):
            def execute(connection, sql, parameters=()):
                cursor = super().execute(sql, parameters)
                if sql == 'PRAGMA table_info(access_keys)' and not connection.in_transaction:
                    rows = cursor.fetchall()
                    barrier.wait(timeout=5)
                    return rows
                return cursor

        def migrate(_):
            with closing(sqlite3.connect(storage.DATABASE_PATH, timeout=10, isolation_level=None,
                                        factory=ConcurrentConnection)) as connection:
                connection.row_factory = sqlite3.Row
                storage._create_schema(connection)

        with ThreadPoolExecutor(max_workers=2) as workers:
            list(workers.map(migrate, range(2)))
        with closing(sqlite3.connect(storage.DATABASE_PATH)) as connection:
            columns = [row[1] for row in connection.execute('PRAGMA table_info(access_keys)')]
        self.assertEqual(columns.count('gemini_json'), 1)


if __name__ == '__main__':
    unittest.main()
