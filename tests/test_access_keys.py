import asyncio
import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from core import storage
from core.access_keys import hash_key
from core.forward.proxy_manager import proxy_manager
from core.key_rotation import provider_key_rotation
from core.routes import admin, images, proxy


class AccessKeyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.enterContext(patch.multiple(
            storage, DATA_DIR=root, DATABASE_PATH=root / 'test.db',
            CONFIG_JSON_PATH=root / 'config.json', USAGE_JSON_PATH=root / 'usage.json',
        ))
        self.enterContext(patch('core.forward.auth.PROXY_API_KEY', 'general-test-key'))
        self.enterContext(patch('core.routes.admin.PROXY_API_KEY', 'general-test-key'))
        self.enterContext(patch('core.routes.proxy.count_input_tokens', return_value=3))
        self.enterContext(patch('core.token_counter.count_output_tokens', return_value=1))
        self.enterContext(patch('core.forward.message.record_usage', new_callable=AsyncMock))
        self.enterContext(patch('core.forward.base.record_usage', new_callable=AsyncMock))
        self.addCleanup(provider_key_rotation.sync, [])
        self.addCleanup(proxy_manager.reset)
        self.config = {
            'providers': [{
                'id': pid, 'name': pid, 'base_url': f'https://{pid}.invalid',
                'keys': [{'key': f'upstream-{pid}'}], 'active_key_index': 0,
                'model_map': {
                    'openai': {'low': f'{pid}-low', 'high': f'{pid}-high'},
                    'anthropic': {'low': f'{pid}-claude', 'high': f'{pid}-claude-high'},
                },
            } for pid in ('a', 'b', 'c')],
            'active_provider': 'a', 'active_image_provider': 'a',
            'active_openai_providers': [{'provider_id': 'a', 'retry_attempts': 1}],
            'active_anthropic_providers': [{'provider_id': 'a', 'retry_attempts': 1}],
            'message_auto_switch_enabled': True, 'message_non_stream_enabled': True,
        }
        storage.save_config(self.config)
        app = FastAPI()
        from app import audit_proxy_request
        app.middleware('http')(audit_proxy_request)
        for router in (admin.router, proxy.router, images.router):
            app.include_router(router)
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test.invalid',
            headers={'Authorization': 'Bearer general-test-key'}, trust_env=False,
        ))
        self.outbound = []
        self.outbound_keys = []
        self.fail_hosts = set()
        self.fail_keys = set()
        upstream = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.MockTransport(self.upstream_response), trust_env=False,
        ))
        for module in ('base', 'message', 'image'):
            self.enterContext(patch(f'core.forward.{module}.get_http_client', return_value=upstream))

    def upstream_response(self, request):
        self.outbound.append((request.url.host, request.url.path, json.loads(request.content)))
        self.outbound_keys.append(request.headers.get('authorization'))
        if request.url.host in self.fail_hosts or request.headers.get('authorization') in self.fail_keys:
            return httpx.Response(503, json={'error': {'message': 'Synthetic failure'}})
        if json.loads(request.content).get('stream'):
            if request.url.path == '/v1/messages':
                events = [
                    {'type': 'message_start', 'message': {'id': 'msg-test', 'type': 'message', 'role': 'assistant', 'content': [], 'usage': {'input_tokens': 3, 'output_tokens': 0}}},
                    {'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}},
                    {'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': 'ok'}},
                    {'type': 'content_block_stop', 'index': 0},
                    {'type': 'message_delta', 'delta': {'stop_reason': 'end_turn'}, 'usage': {'output_tokens': 1}},
                    {'type': 'message_stop'},
                ]
            else:
                events = [
                    {'id': 'chat-test', 'object': 'chat.completion.chunk', 'choices': [{'index': 0, 'delta': {'content': 'ok'}, 'finish_reason': None}]},
                    {'id': 'chat-test', 'object': 'chat.completion.chunk', 'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 3, 'completion_tokens': 1, 'total_tokens': 4}},
                ]
            content = ''.join(f'data: {json.dumps(event)}\n\n' for event in events)
            return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, content=content + 'data: [DONE]\n\n')
        return httpx.Response(200, json={
            'id': 'test', 'choices': [{'message': {'content': 'ok'}}],
            'content': [{'type': 'text', 'text': 'ok'}],
            'usage': {'input_tokens': 3, 'output_tokens': 1},
        })

    async def create_key(self, name='Codex', key='client-codex', **overrides):
        payload = {'name': name, 'key': key, 'enabled': True,
                   'openai': [{'provider_id': 'b', 'model_mode': 'provider', 'retry_attempts': 1}],
                   'anthropic': [{'provider_id': 'c', 'model_mode': 'fixed', 'model': 'fixed-claude', 'retry_attempts': 1}]}
        payload.update(overrides)
        response = await self.client.post('/api/access-keys', json=payload)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    async def send(self, key, path='/v1/chat/completions', model='openai-high', **body):
        return await self.client.post(path, headers={'Authorization': f'Bearer {key}'},
                                      json={'model': model, 'messages': [], **body})

    async def test_invalid_missing_and_dedicated_keys_cannot_read_admin_data(self):
        for key in ('', 'wrong'):
            for path in ('/api/config', '/api/model-map', '/api/usage-stats', '/api/usage/keys', '/api/usage/stability', '/api/access-keys', '/v1/models'):
                response = await self.client.get(path, headers={'Authorization': f'Bearer {key}'})
                self.assertEqual(response.status_code, 401, (path, response.text))
        await self.create_key()
        for path in ('/api/config', '/api/model-map', '/api/usage/keys', '/api/usage/stability', '/api/access-keys'):
            response = await self.client.get(path, headers={'Authorization': 'Bearer client-codex'})
            self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.outbound, [])

    async def test_admin_writes_cannot_be_performed_with_dedicated_or_invalid_keys(self):
        item = await self.create_key()
        before = storage.load_config()
        for key, expected in [('client-codex', 403), ('invalid-key', 401)]:
            for method, path in [
                ('POST', '/api/config'), ('POST', '/api/model-map'),
                ('POST', '/api/model-map/reset'), ('POST', '/api/access-keys'),
                ('PUT', f"/api/access-keys/{item['id']}"), ('DELETE', f"/api/access-keys/{item['id']}"),
                ('POST', '/api/provider-models/discover'), ('POST', '/api/provider-models/test'),
                ('POST', '/api/proxies/test'),
            ]:
                response = await self.client.request(method, path, headers={'Authorization': f'Bearer {key}'}, json={})
                self.assertEqual(response.status_code, expected, (method, path, response.text))
        self.assertEqual(storage.load_config(), before)
        self.assertTrue(storage.find_access_key(key_id=item['id'])['enabled'])
        self.assertEqual(self.outbound, [])

    async def test_keys_route_protocols_and_models_without_changing_general_config(self):
        await self.create_key()
        await self.create_key('Cursor', 'client-cursor', openai=[{
            'provider_id': 'c', 'model_mode': 'fixed', 'model': 'fixed-openai', 'retry_attempts': 1,
        }])
        responses = await asyncio.gather(self.send('client-codex'), self.send('client-cursor'))
        self.assertEqual([r.status_code for r in responses], [200, 200])
        self.assertCountEqual([(r[0], r[2]['model']) for r in self.outbound],
                              [('b.invalid', 'b-high'), ('c.invalid', 'fixed-openai')])
        self.outbound.clear()
        response = await self.send('general-test-key')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((self.outbound[0][0], self.outbound[0][2]['model']), ('a.invalid', 'a-high'))
        response = await self.client.post('/v1/messages', headers={
            'Authorization': '', 'x-api-key': 'client-codex',
        }, json={'model': 'claude-high', 'messages': []})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((self.outbound[-1][0], self.outbound[-1][2]['model']), ('c.invalid', 'fixed-claude'))
        response = await self.send('client-codex', '/v1/responses', input='hello')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.outbound[-1][1], '/v1/responses')
        self.assertEqual(storage.load_config()['active_provider'], 'a')

    async def test_inherited_map_updates_and_backup_uses_own_model(self):
        await self.create_key(openai=[
            {'provider_id': 'b', 'model_mode': 'provider', 'retry_attempts': 1},
            {'provider_id': 'c', 'model_mode': 'fixed', 'model': 'backup-model', 'retry_attempts': 1},
        ])
        self.config['providers'][1]['model_map']['openai']['high'] = 'updated-high'
        storage.save_config(self.config)
        response = await self.send('client-codex')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.outbound[-1][2]['model'], 'updated-high')
        self.fail_hosts.add('b.invalid')
        response = await self.send('client-codex')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((self.outbound[-1][0], self.outbound[-1][2]['model']), ('c.invalid', 'backup-model'))

    async def test_keys_are_hashed_masked_and_survive_config_save(self):
        created = await self.create_key()
        self.assertEqual(created['key'], 'client-codex')
        response = await self.client.get('/api/access-keys')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('client-codex', response.text)
        self.assertNotIn('key_hash', response.text)
        self.assertNotIn('upstream-', response.text)
        with closing(sqlite3.connect(storage.DATABASE_PATH)) as conn:
            dump = '\n'.join(conn.iterdump())
        self.assertNotIn('client-codex', dump)
        response = await self.client.post('/api/config', json=self.config)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.send('client-codex')).status_code, 200)
        response = await self.client.put(f"/api/access-keys/{created['id']}", json={
            'name': 'renamed', 'enabled': False,
            'openai': created['openai'], 'anthropic': created['anthropic'],
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('key', response.json())
        self.assertEqual((await self.send('client-codex')).status_code, 401)
        response = await self.client.delete(f"/api/access-keys/{created['id']}")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.send('client-codex')).status_code, 401)

    async def test_provider_key_choices_are_masked_and_stable(self):
        provider = self.config['providers'][1]
        provider['keys'] = [{'key': 'upstream-first', 'remark': '<first>'}, 'upstream-second', '', {'key': ' '}]
        storage.save_config(self.config)
        response = await self.client.get('/api/access-keys')
        self.assertEqual(response.status_code, 200, response.text)
        choices = response.json()['provider_keys']['b']
        self.assertEqual([item['id'] for item in choices], [hash_key('upstream-first'), hash_key('upstream-second')])
        self.assertEqual(choices[0]['label'], '<first>')
        self.assertNotIn('upstream-', response.text)
        provider['keys'].reverse()
        storage.save_config(self.config)
        choices_after = (await self.client.get('/api/access-keys')).json()['provider_keys']['b']
        self.assertCountEqual([item['id'] for item in choices_after], [item['id'] for item in choices])

    async def test_pinned_provider_keys_override_rotation_for_all_message_paths(self):
        for provider in self.config['providers'][1:]:
            provider['keys'] = [f"{provider['id']}-first", f"{provider['id']}-pinned"]
            provider['key_rotation_enabled'] = True
        storage.save_config(self.config)
        created = await self.create_key(
            openai=[{'provider_id': 'b', 'model_mode': 'fixed', 'model': 'fixed-openai', 'provider_key_id': hash_key('b-pinned')}],
            anthropic=[{'provider_id': 'c', 'model_mode': 'fixed', 'model': 'fixed-claude', 'provider_key_id': hash_key('c-pinned')}],
        )
        self.assertEqual(created['openai'][0]['provider_key_id'], hash_key('b-pinned'))
        for path, expected_key, expected_model in [
            ('/v1/chat/completions', 'b-pinned', 'fixed-openai'),
            ('/v1/responses', 'b-pinned', 'fixed-openai'),
            ('/v1/messages', 'c-pinned', 'fixed-claude'),
        ]:
            for stream in (False, True):
                for _ in range(2):
                    self.outbound_keys.clear()
                    response = await self.send('client-codex', path, stream=stream, input='hello')
                    self.assertEqual(response.status_code, 200, response.text)
                    self.assertEqual(set(self.outbound_keys), {f'Bearer {expected_key}'})
                    self.assertEqual(self.outbound[-1][2]['model'], expected_model)

    async def test_unpinned_slots_keep_provider_selected_key_and_rotation(self):
        provider = self.config['providers'][1]
        provider.update(keys=['b-first', 'b-second'], active_message_key_index=1)
        storage.save_config(self.config)
        await self.create_key()
        await self.send('client-codex')
        self.assertEqual(self.outbound_keys[-1], 'Bearer b-second')
        provider['key_rotation_enabled'] = True
        storage.save_config(self.config)
        self.outbound_keys.clear()
        for _ in range(3):
            self.assertEqual((await self.send('client-codex')).status_code, 200)
        self.assertEqual(self.outbound_keys, ['Bearer b-first', 'Bearer b-second', 'Bearer b-first'])

    async def test_pin_survives_reorder_and_missing_pin_cannot_use_another_key(self):
        provider = self.config['providers'][1]
        provider.update(keys=['b-first', 'b-pinned'], key_rotation_enabled=True)
        storage.save_config(self.config)
        created = await self.create_key(openai=[{'provider_id': 'b', 'provider_key_id': hash_key('b-pinned')}])
        provider['keys'].reverse()
        storage.save_config(self.config)
        self.assertEqual((await self.send('client-codex')).status_code, 200)
        self.assertEqual(self.outbound_keys[-1], 'Bearer b-pinned')
        provider['keys'].remove('b-pinned')
        storage.save_config(self.config)
        self.outbound.clear()
        self.assertEqual((await self.send('client-codex')).status_code, 503)
        self.assertEqual(self.outbound, [])
        item = (await self.client.get('/api/access-keys')).json()['items'][0]
        self.assertEqual(item['invalid_provider_keys'], ['b'])
        response = await self.client.put(f"/api/access-keys/{created['id']}", json={'name': 'still editable'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['openai'][0]['provider_key_id'], hash_key('b-pinned'))
        response = await self.client.put(f"/api/access-keys/{created['id']}", json={'openai': [{'provider_id': 'b', 'provider_key_id': ''}]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.send('client-codex')).status_code, 200)

    async def test_pinned_retries_and_same_provider_backup_keep_separate_keys(self):
        provider = self.config['providers'][1]
        provider.update(keys=['b-primary', 'b-backup'], key_rotation_enabled=True)
        storage.save_config(self.config)
        await self.create_key(openai=[
            {'provider_id': 'b', 'provider_key_id': hash_key('b-primary'), 'retry_attempts': 2},
            {'provider_id': 'b', 'provider_key_id': hash_key('b-backup'), 'retry_attempts': 1},
        ])
        self.fail_keys.add('Bearer b-primary')
        for stream in (False, True):
            self.outbound_keys.clear()
            response = await self.send('client-codex', stream=stream)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertGreaterEqual(self.outbound_keys.count('Bearer b-primary'), 2)
            self.assertEqual(self.outbound_keys[-1], 'Bearer b-backup')

    async def test_invalid_provider_key_binding_is_rejected(self):
        for value in (True, 0, [], {}, 'missing', hash_key('upstream-c')):
            response = await self.client.post('/api/access-keys', json={
                'name': 'invalid binding', 'openai': [{'provider_id': 'b', 'provider_key_id': value}],
            })
            self.assertEqual(response.status_code, 422, response.text)

    async def test_model_discovery_uses_the_explicit_provider_key(self):
        provider = self.config['providers'][1]
        provider['keys'].append({'key': 'b-pinned'})
        storage.save_config(self.config)
        with patch('core.routes.admin._fetch_provider_models', new_callable=AsyncMock,
                   return_value={'openai_models': ['custom-model'], 'anthropic_models': []}) as fetch:
            response = await self.client.get('/api/provider-models', params={
                'provider': 'b', 'provider_key_id': hash_key('b-pinned'),
            })
            self.assertEqual(response.status_code, 200, response.text)
            fetch.assert_awaited_once_with('https://b.invalid', 'b-pinned', 'b')
            fetch.reset_mock()
            response = await self.client.get('/api/provider-models', params={'provider': 'b', 'provider_key_id': hash_key('deleted')})
            self.assertEqual(response.status_code, 400, response.text)
            fetch.assert_not_awaited()

    async def test_protocol_and_image_permissions_do_not_fall_back(self):
        await self.create_key(anthropic=[])
        response = await self.send('client-codex', '/v1/messages', 'claude-high')
        self.assertEqual(response.status_code, 403, response.text)
        for path in ('/v1/images/generations', '/v1/images/edits'):
            response = await self.send('client-codex', path)
            self.assertEqual(response.status_code, 403, response.text)
        response = await self.client.get('/v1/images/task/test', headers={'Authorization': 'Bearer client-codex'})
        self.assertEqual(response.status_code, 403, response.text)
        response = await self.client.get('/v1/models', headers={'Authorization': 'Bearer client-codex'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('claude-', response.text)
        self.assertIn('openai-high', response.text)
        self.config['providers'][1]['archived'] = True
        storage.save_config(self.config)
        response = await self.send('client-codex')
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(self.outbound, [])

    async def test_validation_and_duplicate_keys(self):
        created = await self.create_key()
        for payload, expected in [
            ({'key': 'general-test-key'}, 409), ({'key': 'client-codex'}, 409),
            ({'enabled': 'yes'}, 422), ({'openai': [{'provider_id': 'missing'}]}, 422),
            ({'openai': [{'provider_id': 'b', 'model_mode': 'fixed', 'model': ''}]}, 422),
            ({'openai': [{'provider_id': 'b', 'timeout_seconds': True}]}, 422),
        ]:
            body = {'name': 'new', 'key': 'new-key', 'openai': [], 'anthropic': []}
            body.update(payload)
            response = await self.client.post('/api/access-keys', json=body)
            self.assertEqual(response.status_code, expected, response.text)
        response = await self.client.put(f"/api/access-keys/{created['id']}", json={
            'name': 'renamed', 'key': 'replacement-key', 'enabled': True,
            'openai': created['openai'], 'anthropic': [],
        })
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(storage.find_access_key(key_id=created['id'])['name'], 'Codex')
        self.assertEqual((await self.send('client-codex')).status_code, 200)
        self.assertEqual((await self.send('replacement-key')).status_code, 401)

    async def test_saved_keys_can_be_copied_repeatedly_and_survive_metadata_updates(self):
        for name, raw in [('manual', 'client-manual'), ('generated', '')]:
            created = await self.create_key(name, raw)
            secret = created['key']
            for _ in range(2):
                response = await self.client.get(f"/api/access-keys/{created['id']}/secret")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), {'key': secret})
                self.assertEqual(response.headers.get('cache-control'), 'no-store')
            response = await self.client.put(f"/api/access-keys/{created['id']}", json={
                'name': f'{name}-renamed', 'enabled': False, 'anthropic': [],
            })
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn('key', response.json())
            storage.initialize_storage()
            response = await self.client.get(f"/api/access-keys/{created['id']}/secret")
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['key'], secret)
            listed = await self.client.get('/api/access-keys')
            self.assertNotIn(secret, listed.text)
            self.assertNotIn('encrypted_key', listed.text)
            with closing(sqlite3.connect(storage.DATABASE_PATH)) as conn:
                self.assertNotIn(secret, '\n'.join(conn.iterdump()))

    async def test_secret_endpoint_is_admin_only_and_deleted_keys_cannot_be_copied(self):
        item = await self.create_key()
        path = f"/api/access-keys/{item['id']}/secret"
        for key, expected in [('', 401), ('wrong', 401), ('client-codex', 403)]:
            response = await self.client.get(path, headers={'Authorization': f'Bearer {key}'})
            self.assertEqual(response.status_code, expected, response.text)
            self.assertNotIn('client-codex', response.text)
        response = await self.client.get('/api/access-keys/missing/secret')
        self.assertEqual(response.status_code, 404, response.text)
        await self.client.delete(f"/api/access-keys/{item['id']}")
        self.assertEqual((await self.client.get(path)).status_code, 404)

    async def test_changing_admin_key_does_not_lose_saved_client_secrets(self):
        item = await self.create_key()
        with patch('core.forward.auth.PROXY_API_KEY', 'new-admin-key'):
            response = await self.client.get(f"/api/access-keys/{item['id']}/secret", headers={
                'Authorization': 'Bearer new-admin-key',
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['key'], 'client-codex')

    async def test_legacy_key_upgrade_preserves_credentials_and_accepts_only_original_value(self):
        item = await self.create_key()
        before = storage.find_access_key(key_id=item['id'])
        with closing(sqlite3.connect(storage.DATABASE_PATH)) as conn:
            conn.execute('ALTER TABLE access_keys DROP COLUMN encrypted_key')
            conn.execute("UPDATE schema_metadata SET value = '4' WHERE key = 'schema_version'")
            conn.commit()
        storage.initialize_storage()
        current = storage.find_access_key(key_id=item['id'])
        self.assertEqual(current['key_hash'], before['key_hash'])
        self.assertEqual(current['openai'], before['openai'])
        self.assertEqual((await self.send('client-codex')).status_code, 200)
        path = f"/api/access-keys/{item['id']}/secret"
        response = await self.client.get(path)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertNotIn('client-codex', response.text)
        listed = await self.client.get('/api/access-keys')
        self.assertFalse(listed.json()['items'][0]['can_copy'])
        response = await self.client.put(f"/api/access-keys/{item['id']}", json={'key': 'changed-value'})
        self.assertEqual(response.status_code, 409, response.text)
        response = await self.client.put(f"/api/access-keys/{item['id']}", json={'key': 'client-codex'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn('key', response.json())
        response = await self.client.get(path)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['key'], 'client-codex')
        listed = await self.client.get('/api/access-keys')
        self.assertTrue(listed.json()['items'][0]['can_copy'])

    async def test_concurrent_legacy_schema_migration_serializes_column_checks(self):
        saved = storage.load_config()
        with closing(sqlite3.connect(storage.DATABASE_PATH)) as conn:
            conn.execute('ALTER TABLE access_keys DROP COLUMN encrypted_key')
            conn.commit()
        barrier = threading.Barrier(2)

        class ConcurrentConnection(sqlite3.Connection):
            def execute(connection, sql, parameters=()):
                cursor = super().execute(sql, parameters)
                if sql == 'PRAGMA table_info(access_keys)' and not connection.in_transaction:
                    rows = cursor.fetchall()
                    barrier.wait(timeout=5)
                    return rows
                return cursor

        def migrate():
            with closing(sqlite3.connect(storage.DATABASE_PATH, timeout=10, isolation_level=None,
                                        factory=ConcurrentConnection)) as conn:
                conn.row_factory = sqlite3.Row
                storage._create_schema(conn)

        with ThreadPoolExecutor(max_workers=2) as workers:
            list(workers.map(lambda _: migrate(), range(2)))
        self.assertEqual(storage.load_config(), saved)

    async def test_missing_encryption_file_does_not_replace_it_or_break_authentication(self):
        item = await self.create_key()
        key_file = storage.DATA_DIR / 'access_keys.key'
        self.assertTrue(key_file.is_file())
        key_file.unlink()
        response = await self.client.get(f"/api/access-keys/{item['id']}/secret")
        self.assertEqual(response.status_code, 503, response.text)
        self.assertNotIn('client-codex', response.text)
        self.assertFalse(key_file.exists())
        self.assertEqual((await self.send('client-codex')).status_code, 200)
        response = await self.client.post('/api/access-keys', json={'name': 'new'})
        self.assertEqual(response.status_code, 503, response.text)
        self.assertFalse(key_file.exists())
        self.assertEqual(len(storage.load_access_keys()), 1)

    async def test_corrupt_or_swapped_ciphertext_does_not_reveal_another_secret(self):
        first = await self.create_key()
        second = await self.create_key('other', 'client-other')
        with closing(sqlite3.connect(storage.DATABASE_PATH)) as conn:
            encrypted = conn.execute('SELECT encrypted_key FROM access_keys WHERE id=?', (second['id'],)).fetchone()[0]
            conn.execute('UPDATE access_keys SET encrypted_key=? WHERE id=?', (encrypted, first['id']))
            conn.commit()
        response = await self.client.get(f"/api/access-keys/{first['id']}/secret")
        self.assertEqual(response.status_code, 503, response.text)
        self.assertNotIn('client-other', response.text)
        with closing(sqlite3.connect(storage.DATABASE_PATH)) as conn:
            conn.execute('UPDATE access_keys SET encrypted_key=? WHERE id=?', ('invalid-ciphertext', first['id']))
            conn.commit()
        response = await self.client.get(f"/api/access-keys/{first['id']}/secret")
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual((await self.send('client-codex')).status_code, 200)

    async def test_usage_key_filter_scopes_totals_trends_models_and_pages(self):
        first = await self.create_key()
        second = await self.create_key('Cursor', 'client-cursor')
        for key_id, name, model, status, tokens in [
            (first['id'], 'Codex', 'model-b', 200, 12),
            (first['id'], 'Codex', 'model-b', 503, 0),
            (second['id'], 'Cursor', 'model-c', 200, 30),
            ('general', '通用 Key', 'model-a', 200, 7),
            ('', '', 'legacy', 200, 5),
        ]:
            storage.record_request_audit(
                request_id=f'{name}-{status}', model=model, status_code=status,
                total_latency_ms=20, total_tokens=tokens,
                access_key_id=key_id, access_key_name=name,
            )
        response = await self.client.get('/api/usage-stats', params={'access_key_id': first['id']})
        self.assertEqual(response.status_code, 200, response.text)
        stats = response.json()
        self.assertEqual((stats['total_requests'], stats['total_tokens']), (2, 12))
        self.assertEqual((stats['today_requests'], stats['today_tokens']), (2, 12))
        response = await self.client.get('/api/usage/stability', params={'access_key_id': first['id']})
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual((data['summary']['total'], data['summary']['failed']), (2, 1))
        self.assertEqual(sum(row['total'] for row in data['trend']), 2)
        self.assertEqual([row['model'] for row in data['models']], ['model-b'])
        self.assertEqual(data['pagination']['total'], 2)
        self.assertTrue(all(row['access_key_id'] == first['id'] for row in data['requests']))
        response = await self.client.get('/api/usage/stability', params={
            'access_key_id': first['id'], 'status': 'success', 'model': 'model-b',
        })
        self.assertEqual(response.json()['summary']['total'], 1)
        response = await self.client.get('/api/usage-stats', params={'access_key_id': 'general'})
        self.assertEqual((response.json()['total_requests'], response.json()['total_tokens']), (2, 12))
        response = await self.client.get('/api/usage-stats', params={'access_key_id': "' OR 1=1 --"})
        self.assertEqual(response.json()['total_requests'], 0)

    async def test_usage_filter_retains_deleted_keys_and_current_names_without_secrets(self):
        item = await self.create_key()
        storage.record_request_audit(
            request_id='historical', model='model-b', status_code=200, total_latency_ms=20,
            access_key_id=item['id'], access_key_name='old-name', total_tokens=12,
        )
        await self.client.put(f"/api/access-keys/{item['id']}", json={'name': 'new-name'})
        response = await self.client.get('/api/usage/keys')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('new-name', response.text)
        self.assertNotIn('client-codex', response.text)
        self.assertNotIn('key_hash', response.text)
        await self.client.delete(f"/api/access-keys/{item['id']}")
        response = await self.client.get('/api/usage/keys')
        historical = next(key for key in response.json()['items'] if key['id'] == item['id'])
        self.assertTrue(historical['deleted'])
        self.assertEqual(historical['name'], 'old-name')
        response = await self.client.get('/api/usage-stats', params={'access_key_id': item['id']})
        self.assertEqual(response.json()['total_tokens'], 12)

    async def test_proxy_audit_tags_general_dedicated_and_invalid_credentials(self):
        from app import audit_proxy_request
        app = FastAPI()
        app.middleware('http')(audit_proxy_request)
        app.include_router(proxy.router)
        item = await self.create_key()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test.invalid') as client:
            for key in ('client-codex', 'general-test-key', 'invalid-key'):
                await client.post('/v1/chat/completions', headers={'Authorization': f'Bearer {key}'},
                                  json={'model': 'openai-high', 'messages': []})
        rows = storage.load_usage_stability(None, None)['requests']
        self.assertEqual([row['access_key_id'] for row in rows], ['unauthenticated', 'general', item['id']])
        self.assertEqual(rows[-1]['access_key_name'], 'Codex')

    async def test_stream_and_forced_stream_aggregation_stay_in_dedicated_slots(self):
        await self.create_key()
        for path, model, host in [('/v1/chat/completions', 'openai-high', 'b.invalid'),
                                  ('/v1/messages', 'claude-high', 'c.invalid')]:
            response = await self.send('client-codex', path, model, stream=True)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIn('text/event-stream', response.headers['content-type'])
            self.assertIn('ok', response.text)
            self.assertEqual(self.outbound[-1][0], host)
        self.config['message_non_stream_enabled'] = False
        storage.save_config(self.config)
        response = await self.send('client-codex')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['choices'][0]['message']['content'], 'ok')
        self.assertTrue(self.outbound[-1][2]['stream'])
        self.assertEqual(self.outbound[-1][0], 'b.invalid')

    async def test_unusable_selected_upstream_key_is_not_sent_or_replaced_by_general(self):
        await self.create_key()
        self.config['providers'][1]['keys'] = ['', 'valid-but-not-selected']
        storage.save_config(self.config)
        response = await self.send('client-codex')
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(self.outbound, [])

    async def test_storage_upgrade_preserves_config_and_does_not_rewrite_current_schema(self):
        saved = storage.load_config()
        with closing(sqlite3.connect(storage.DATABASE_PATH)) as conn:
            conn.execute('DROP TABLE access_keys')
            conn.execute("UPDATE schema_metadata SET value = '3' WHERE key = 'schema_version'")
            conn.commit()
        storage.initialize_storage()
        self.assertEqual(storage.load_config(), saved)
        self.assertEqual(storage.load_access_keys(), [])
        with closing(sqlite3.connect(storage.DATABASE_PATH)) as conn:
            self.assertEqual(conn.execute("SELECT value FROM schema_metadata WHERE key = 'schema_version'").fetchone()[0], str(storage.SCHEMA_VERSION))
        statements = []
        original_connect = sqlite3.connect
        def connect(*args, **kwargs):
            connection = original_connect(*args, **kwargs)
            connection.set_trace_callback(statements.append)
            return connection
        with patch.object(storage.sqlite3, 'connect', new=connect):
            storage.initialize_storage()
        self.assertFalse(any('INSERT OR REPLACE INTO schema_metadata' in sql for sql in statements))
        self.assertNotIn('BEGIN IMMEDIATE', statements)

    async def test_key_statistics_respect_timezone_and_keep_pagination_scoped(self):
        item = await self.create_key()
        for index in range(12):
            storage.record_request_audit(
                request_id=f'page-{index}', model='model-b', status_code=200, total_latency_ms=10,
                access_key_id=item['id'], access_key_name='Codex', total_tokens=2,
            )
        with closing(sqlite3.connect(storage.DATABASE_PATH)) as conn:
            conn.execute("UPDATE request_audit SET created_at = '2026-11-27T23:00:00+00:00'")
            conn.commit()
        self.assertEqual(storage.load_usage_stats('2026-11-28', item['id'], 480)['today_requests'], 12)
        self.assertEqual(storage.load_usage_stats('2026-11-28', item['id'], 0)['today_requests'], 0)
        response = await self.client.get('/api/usage/stability', params={
            'access_key_id': item['id'], 'start_date': '2026-11-28', 'end_date': '2026-11-28',
            'timezone_offset_minutes': 480, 'page': 2,
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['pagination'], {'page': 2, 'page_size': 10, 'total': 12, 'pages': 2})
        self.assertEqual(len(response.json()['requests']), 2)
        response = await self.client.get('/api/usage/stability', params={
            'access_key_id': item['id'], 'start_date': '2026-11-28', 'end_date': '2026-11-28',
            'timezone_offset_minutes': 0,
        })
        self.assertEqual(response.json()['summary']['total'], 0)


if __name__ == '__main__':
    unittest.main()
