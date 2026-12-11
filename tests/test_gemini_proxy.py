import importlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI

from core import storage
from core.forward.proxy_manager import proxy_manager
from core.key_rotation import provider_key_rotation


class GeminiProxyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.enterContext(patch.multiple(storage, DATA_DIR=root, DATABASE_PATH=root / 'test.db',
                                        CONFIG_JSON_PATH=root / 'config.json', USAGE_JSON_PATH=root / 'usage.json'))
        self.enterContext(patch('core.forward.auth.PROXY_API_KEY', 'proxy-key'))
        self.enterContext(patch('core.forward.message.record_usage', new_callable=AsyncMock))
        self.addCleanup(provider_key_rotation.sync, [])
        self.addCleanup(proxy_manager.reset)
        self.config = {
            'providers': [{'id': pid, 'name': pid, 'base_url': f'https://{pid}.invalid/v1beta',
                           'keys': [{'key': f'upstream-{pid}'}],
                           'model_map': {'gemini': {'high': f'{pid}-model'}}}
                          for pid in ('a', 'b')],
            'active_gemini_providers': [{'provider_id': pid, 'retry_attempts': 1} for pid in ('a', 'b')],
            'message_auto_switch_enabled': True, 'message_non_stream_enabled': True,
        }
        storage.save_config(self.config)
        self.outbound = []
        self.fail_hosts = set()
        self.safety = False
        self.native_body = {'systemInstruction': {'parts': [{'text': 'Be helpful'}]},
                            'contents': [{'role': 'user', 'parts': [{'text': 'hello'},
                                         {'inlineData': {'mimeType': 'image/png', 'data': 'AA=='}},
                                         {'functionResponse': {'name': 'weather', 'response': {'ok': True}}}]}],
                            'tools': [{'functionDeclarations': [{'name': 'weather', 'parameters': {'type': 'OBJECT'}}]}],
                            'generationConfig': {'temperature': 0.4}, 'extraField': {'preserve': True}}
        self.result = {'candidates': [{'index': 0, 'content': {'role': 'model', 'parts': [{'text': 'hello'}]},
                                       'finishReason': 'STOP'}],
                       'usageMetadata': {'promptTokenCount': 3, 'candidatesTokenCount': 1,
                                         'thoughtsTokenCount': 2, 'totalTokenCount': 6}}
        upstream = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.MockTransport(self.respond), trust_env=False))
        self.enterContext(patch('core.forward.message.get_http_client', return_value=upstream))
        self.enterContext(patch('core.forward.http_client.get_http_client', return_value=upstream))
        # Import in setup so an absent router is reported as the missing feature.
        try:
            self.gemini = importlib.import_module('core.routes.gemini')
        except ModuleNotFoundError:
            self.fail('Gemini native router is not implemented')
        self.enterContext(patch.object(self.gemini, 'get_http_client', return_value=upstream))
        app = FastAPI()
        from app import audit_proxy_request
        app.middleware('http')(audit_proxy_request)
        app.include_router(self.gemini.router)
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://test.invalid', trust_env=False))

    def respond(self, request):
        self.outbound.append(request)
        if request.url.host in self.fail_hosts:
            return httpx.Response(503, json={'error': {'message': 'unavailable'}})
        if request.method == 'GET':
            models = [{'name': f'models/{request.url.host[0]}-model',
                       'supportedGenerationMethods': ['generateContent'], 'inputTokenLimit': 1000}]
            if request.url.path.rsplit('/', 1)[-1] != 'models':
                return httpx.Response(200, json={**models[0], 'name': 'models/' + request.url.path.rsplit('/', 1)[-1]})
            return httpx.Response(200, json={'models': models, 'nextPageToken': 'next'})
        data = {'promptFeedback': {'blockReason': 'SAFETY'}} if self.safety else self.result
        if ':streamGenerateContent' in request.url.path:
            return httpx.Response(200, headers={'content-type': 'text/event-stream'},
                                  content=f'data: {json.dumps(data)}\n\n')
        return httpx.Response(200, json=data)

    async def send(self, path='/v1beta/models/gemini-high:generateContent', headers=None):
        return await self.client.post(path, headers=headers or {'x-goog-api-key': 'proxy-key'}, json=self.native_body)

    async def test_native_body_auth_model_path_and_usage_are_preserved(self):
        response = await self.send()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), self.result)
        sent = self.outbound[0]
        self.assertEqual(sent.url.path, '/v1beta/models/a-model:generateContent')
        self.assertEqual(json.loads(sent.content), self.native_body)
        self.assertEqual(sent.headers['x-goog-api-key'], 'upstream-a')
        self.assertNotIn('authorization', sent.headers)
        self.assertNotIn('x-api-key', sent.headers)
        self.assertIn('x-request-id', response.headers)
        audit = storage.load_usage_stability(None, None)['requests'][0]
        self.assertEqual((audit['input_tokens'], audit['output_tokens'], audit['total_tokens']), (3, 1, 6))
        self.assertIs(audit['client_stream'], False)
        self.assertIs(audit['upstream_stream'], False)
        self.assertEqual(audit['access_key_id'], 'general')

    async def test_header_query_and_bearer_credentials(self):
        for headers, suffix in [({'x-goog-api-key': 'proxy-key'}, ''), ({}, '?key=proxy-key'),
                                ({'Authorization': 'Bearer proxy-key'}, '')]:
            response = await self.client.post('/v1beta/models/gemini-high:generateContent' + suffix,
                                              headers=headers, json=self.native_body)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertNotIn('key', self.outbound[-1].url.params)
        response = await self.send(headers={'x-goog-api-key': 'wrong'})
        self.assertEqual(response.status_code, 401)

    async def test_stream_is_sse_without_openai_done_and_body_stream_flag(self):
        response = await self.send('/v1beta/models/gemini-high:streamGenerateContent?alt=sse&key=proxy-key')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('data:', response.text)
        self.assertNotIn('[DONE]', response.text)
        self.assertEqual(self.outbound[0].url.params.get('alt'), 'sse')
        self.assertEqual(json.loads(self.outbound[0].content), self.native_body)
        audit = storage.load_usage_stability(None, None)['requests'][0]
        self.assertEqual((audit['input_tokens'], audit['output_tokens'], audit['total_tokens']), (3, 1, 6))
        self.assertIs(audit['client_stream'], True)
        self.assertIs(audit['upstream_stream'], True)

    async def test_version_and_backup_model_are_resolved_per_attempt(self):
        self.config['providers'][0]['base_url'] = 'https://a.invalid'
        self.config['providers'][1]['base_url'] = 'https://b.invalid/v1'
        storage.save_config(self.config)
        self.fail_hosts.add('a.invalid')
        response = await self.send('/v1/models/gemini-high:generateContent')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([r.url.path for r in self.outbound], [
            '/v1/models/a-model:generateContent', '/v1/models/b-model:generateContent'])

    async def test_non_stream_setting_aggregates_native_stream(self):
        self.config['message_non_stream_enabled'] = False
        storage.save_config(self.config)
        response = await self.send()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), self.result)
        self.assertIn(':streamGenerateContent', self.outbound[0].url.path)

    async def test_safety_block_is_valid_and_not_retried(self):
        self.safety = True
        response = await self.send()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['promptFeedback']['blockReason'], 'SAFETY')
        self.assertEqual(len(self.outbound), 1)

    async def test_invalid_body_and_non_sse_mode_do_not_reach_upstream(self):
        response = await self.client.post('/v1beta/models/a:generateContent', json=[],
                                          headers={'x-goog-api-key': 'proxy-key'})
        self.assertEqual(response.status_code, 400)
        response = await self.send('/v1beta/models/a:streamGenerateContent?alt=json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.outbound, [])

    async def test_native_model_discovery_preserves_schema_and_pagination(self):
        response = await self.client.get('/v1beta/models?pageSize=1&pageToken=opaque&key=proxy-key')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('models', response.json())
        self.assertEqual(response.json()['nextPageToken'], 'next')
        self.assertEqual(self.outbound[0].url.params.get('pageToken'), 'opaque')
        self.assertEqual(self.outbound[0].headers.get('x-goog-api-key'), 'upstream-a')
        self.assertNotIn('authorization', self.outbound[0].headers)
        self.assertNotIn('x-api-key', self.outbound[0].headers)
        self.assertNotIn('key', self.outbound[0].url.params)

    async def test_native_model_detail_and_dedicated_fixed_model(self):
        from core.access_keys import write_access_key
        write_access_key({'name': 'fixed', 'key': 'fixed-key', 'gemini': [
            {'provider_id': 'b', 'model_mode': 'fixed', 'model': 'b-model', 'retry_attempts': 1}]}, 'proxy-key')
        response = await self.client.get('/v1beta/models/b-model', headers={'x-goog-api-key': 'fixed-key'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.outbound[-1].url.path, '/v1beta/models/b-model')
        response = await self.client.get('/v1beta/models/forbidden', headers={'x-goog-api-key': 'fixed-key'})
        self.assertEqual(response.status_code, 404, response.text)
        response = await self.send(headers={'x-goog-api-key': 'fixed-key'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.outbound[-1].url.host, 'b.invalid')
        self.assertEqual(self.outbound[-1].url.path, '/v1beta/models/b-model:generateContent')
        audit = storage.load_usage_stability(None, None)['requests'][0]
        self.assertEqual(audit['access_key_name'], 'fixed')
        self.assertNotIn(audit['access_key_id'], {'general', 'unauthenticated', ''})

    async def test_upstream_native_errors_are_preserved(self):
        self.fail_hosts.update({'a.invalid', 'b.invalid'})
        response = await self.send()
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json(), {'error': {'message': 'unavailable'}})

    async def test_one_unmapped_slot_does_not_disable_valid_generation_slot(self):
        for invalid_index, expected_host in [(0, 'b.invalid'), (1, 'a.invalid')]:
            with self.subTest(invalid_index=invalid_index):
                self.config['providers'][invalid_index]['model_map']['gemini']['high'] = ''
                storage.save_config(self.config)
                self.outbound.clear()
                response = await self.send()
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(self.outbound[0].url.host, expected_host)
                self.config['providers'][invalid_index]['model_map']['gemini']['high'] = f'{"ab"[invalid_index]}-model'

    async def test_model_detail_skips_unmapped_primary(self):
        self.config['providers'][0]['model_map']['gemini']['high'] = ''
        storage.save_config(self.config)
        response = await self.client.get('/v1beta/models/gemini-high', headers={'x-goog-api-key': 'proxy-key'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.outbound[0].url.host, 'b.invalid')
        self.assertEqual(response.json()['name'], 'models/gemini-high')

    async def test_dedicated_model_list_projects_alias_metadata(self):
        from core.access_keys import write_access_key
        write_access_key({'name': 'aliases', 'key': 'alias-key', 'gemini': [
            {'provider_id': 'a', 'retry_attempts': 1}]}, 'proxy-key')
        response = await self.client.get('/v1beta/models', headers={'x-goog-api-key': 'alias-key'})
        self.assertEqual(response.status_code, 200, response.text)
        models = {item['name']: item for item in response.json()['models']}
        self.assertIn('models/gemini-high', models)
        self.assertEqual(models['models/gemini-high']['inputTokenLimit'], 1000)
        self.assertEqual(response.json()['nextPageToken'], 'next')

    async def test_prefixed_fixed_model_is_visible_in_dedicated_list(self):
        from core.access_keys import write_access_key
        write_access_key({'name': 'prefixed', 'key': 'prefixed-key', 'gemini': [
            {'provider_id': 'a', 'model_mode': 'fixed', 'model': 'models/a-model', 'retry_attempts': 1}]}, 'proxy-key')
        response = await self.client.get('/v1beta/models', headers={'x-goog-api-key': 'prefixed-key'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('models/gemini-high', {item['name'] for item in response.json()['models']})

    async def test_local_errors_use_native_error_envelope(self):
        response = await self.send(headers={'x-goog-api-key': 'wrong'})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()['error']['code'], 401)
        self.assertEqual(response.json()['error']['status'], 'UNAUTHENTICATED')
        response = await self.send('/v1beta/models/a:streamGenerateContent?alt=json')
        self.assertEqual(response.json()['error']['status'], 'INVALID_ARGUMENT')

    async def test_dedicated_key_without_gemini_cannot_fall_back(self):
        from core.access_keys import write_access_key
        write_access_key({'name': 'restricted', 'key': 'restricted-key', 'openai': [], 'anthropic': [], 'gemini': []}, 'proxy-key')
        response = await self.send(headers={'x-goog-api-key': 'restricted-key'})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.outbound, [])
