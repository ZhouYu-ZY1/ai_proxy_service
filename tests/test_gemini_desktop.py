"""Native Gemini desktop capture, lossless edits, and worker observation."""
import asyncio
from contextlib import ExitStack
from copy import deepcopy
import json
import logging
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from desktop.events import merge_update
from desktop.live_requests import LiveRequest
from desktop.monitor import RequestMonitor, ResponseReader, current_record, current_upstream, upstream_hooks
from desktop.payloads import display_messages, replay_body
from desktop.worker import EventLog, install_observer_hooks


def native_body():
    return {
        'systemInstruction': {'role': 'system', 'parts': [{'text': 'keep system'}, {'text': 'second'}]},
        'contents': [
            {'role': 'user', 'parts': [{'text': 'original'}, {'inlineData': {'mimeType': 'image/png', 'data': 'abc'}}], 'extra': True},
            {'role': 'model', 'parts': [{'text': 'thinking', 'thought': True, 'thoughtSignature': 'opaque'},
                                        {'functionCall': {'name': 'lookup', 'args': {'city': 'Paris'}}, 'thoughtSignature': 'tool-signature'}]},
            {'role': 'user', 'parts': [{'functionResponse': {'name': 'lookup', 'response': {'ok': True}}},
                                      {'fileData': {'mimeType': 'image/png', 'fileUri': 'gs://image'}}]},
        ],
        'tools': [{'functionDeclarations': [{'name': 'lookup', 'parameters': {'type': 'OBJECT'}}]}],
        'toolConfig': {'functionCallingConfig': {'mode': 'AUTO'}},
        'generationConfig': {'temperature': 0.2, 'thinkingConfig': {'includeThoughts': True}},
        'safetySettings': [{'category': 'HARM_CATEGORY_HATE_SPEECH', 'threshold': 'BLOCK_NONE'}],
        'cachedContent': 'cachedContents/cache', 'unknownFutureField': {'keep': [1, 2]},
    }


def reply(text='hello', finish=True):
    candidate = {'index': 0, 'content': {'role': 'model', 'parts': [{'text': text}]}}
    if finish:
        candidate['finishReason'] = 'STOP'
    return {'candidates': [candidate], 'usageMetadata': {'promptTokenCount': 11, 'candidatesTokenCount': 7, 'totalTokenCount': 18}}


class GeminiPayloadTests(unittest.TestCase):
    def test_native_parts_and_roles_are_visible_and_round_trip_losslessly(self):
        body = native_body()
        original = deepcopy(body)
        messages = display_messages(body)
        self.assertEqual([item['role'] for item in messages], ['system', 'user', 'assistant', 'user'])
        self.assertEqual([item['source'] for item in messages], ['systemInstruction', 'contents:0', 'contents:1', 'contents:2'])
        self.assertEqual(json.loads(messages[0]['content']), body['systemInstruction']['parts'])
        for item, content in zip(messages[1:], body['contents']):
            self.assertEqual(json.loads(item['content']), content['parts'])
        self.assertEqual(replay_body(body, messages), original)
        self.assertEqual(body, original)

    def test_edit_changes_only_requested_parts_and_preserves_signatures_and_metadata(self):
        body = native_body()
        original = deepcopy(body)
        messages = display_messages(body)
        self.assertEqual(len(messages), 4, 'Gemini contents must be editable')
        parts = json.loads(messages[1]['content'])
        parts[0]['text'] = 'edited'
        messages[1]['content'] = json.dumps(parts)
        changed = replay_body(body, messages)
        expected = deepcopy(body)
        expected['contents'][0]['parts'][0]['text'] = 'edited'
        self.assertEqual(changed, expected)
        self.assertEqual(body, original)

    def test_system_edit_and_deletion_preserve_other_body_fields(self):
        body = native_body()
        messages = display_messages(body)
        self.assertEqual(len(messages), 4)
        messages[0]['content'] = json.dumps([{'text': 'new system'}])
        changed = replay_body(body, messages)
        self.assertEqual(changed['systemInstruction'], {'role': 'system', 'parts': [{'text': 'new system'}]})
        deleted = replay_body(body, messages[1:2])
        expected = deepcopy(body)
        expected.pop('systemInstruction')
        expected['contents'] = expected['contents'][:1]
        self.assertEqual(deleted, expected)

    def test_invalid_structured_edits_leave_original_untouched(self):
        body = native_body()
        original = deepcopy(body)
        messages = display_messages(body)
        self.assertEqual(len(messages), 4)
        for invalid in ('plain text', '{}'):
            edited = deepcopy(messages)
            edited[1]['content'] = invalid
            with self.assertRaises(ValueError):
                replay_body(body, edited)
        with self.assertRaises(ValueError):
            replay_body(body, messages[:1] + messages[2:3])
        self.assertEqual(body, original)

    def test_replacement_scope_discards_query_key_and_preserves_stream_option(self):
        scope = {'type': 'http', 'path': '/v1beta/models/gemini:streamGenerateContent',
                 'query_string': b'key=client-secret&alt=sse&key=duplicate-secret', 'headers': [], 'state': {}}
        request = LiveRequest.replacement_request(scope, AsyncMock(), b'{}')
        self.assertEqual(request.scope['query_string'], b'alt=sse')
        self.assertEqual(request.headers['x-goog-api-key'], 'client-secret')
        self.assertEqual(scope['query_string'], b'key=client-secret&alt=sse&key=duplicate-secret')


class GeminiReaderTests(unittest.TestCase):
    def test_sync_extracts_text_tools_and_native_usage(self):
        record = {'tokens': 0}
        reader = ResponseReader(record)
        data = reply()
        data['candidates'][0]['content']['parts'].append({'functionCall': {'name': 'lookup', 'args': {'city': 'Paris'}}, 'thoughtSignature': 'opaque'})
        reader.feed(json.dumps(data).encode(), final=True)
        self.assertIn('hello', record.get('response', ''))
        self.assertIn('lookup', record['response'])
        self.assertIn('Paris', record['response'])
        self.assertEqual(record['tokens'], 7)

    def test_split_utf8_sse_and_usage_only_trailer_need_no_done_marker(self):
        record = {'tokens': 0}
        reader = ResponseReader(record)
        reader.sse = True
        frames = [{'candidates': [{'content': {'parts': [{'text': '你好'}]}}]},
                  {'candidates': [{'content': {'parts': [{'functionCall': {'name': 'lookup', 'args': {'id': 1}}}]}, 'finishReason': 'STOP'}]},
                  {'usageMetadata': {'candidatesTokenCount': 9}}]
        raw = ''.join('data: ' + json.dumps(frame, ensure_ascii=False) + '\n\n' for frame in frames).encode()
        for byte in raw:
            reader.feed(bytes([byte]))
        reader.feed(b'', final=True)
        self.assertIn('你好', record.get('response', ''))
        self.assertIn('lookup', record['response'])
        self.assertEqual(record['tokens'], 9)
        self.assertTrue(reader.ended)

    def test_unfinished_native_sse_remains_interrupted(self):
        reader = ResponseReader({})
        reader.sse = True
        reader.feed(('data: ' + json.dumps(reply(finish=False)) + '\n\n').encode(), final=True)
        self.assertFalse(reader.ended)


class GeminiMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.events, self.records, self.tasks = [], {}, []
        self.app = FastAPI()
        self.monitor = RequestMonitor(self.app, self.emit)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.monitor), base_url='http://local')

    async def asyncTearDown(self):
        for task in self.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.client.aclose()

    def emit(self, event):
        self.events.append(event)
        if event['type'] == 'request':
            self.records[event['data']['id']] = deepcopy(event['data'])
        elif event['type'] == 'request-update':
            merge_update(self.records[event['data']['id']], deepcopy(event['data']))

    def route(self, path, operation):
        @self.app.post(path)
        async def endpoint(request: Request):
            request.state.audit_access_key_id = 'general'
            control = getattr(request.state, 'desktop_edit', None)
            return await control.run(operation, request) if control else await operation(request)

    def start(self, path, body=None):
        task = asyncio.create_task(self.client.post(path, json=body or native_body(), headers={'x-goog-api-key': 'client-secret-do-not-retain'}))
        self.tasks.append(task)
        return task

    async def test_native_sync_and_sse_capture_path_model_and_exact_wire_bytes(self):
        for version in ('v1beta', 'v1'):
            for stream in (False, True):
                path = f'/{version}/models/gemini-client:{"streamGenerateContent" if stream else "generateContent"}'
                raw = json.dumps(reply(), ensure_ascii=False).encode()
                wire = b'data: ' + raw + b'\n\n' if stream else raw

                async def operation(request, wire=wire, stream=stream):
                    await request.json()
                    if stream:
                        async def chunks():
                            yield wire[:23]
                            yield wire[23:]
                        return StreamingResponse(chunks(), media_type='text/event-stream')
                    return JSONResponse(reply())

                self.route(path, operation)
                response = await self.start(path + '?key=query-secret&alt=sse')
                self.assertEqual(response.status_code, 200)
                self.assertTrue(self.records, 'Native Gemini requests must be monitored')
                record = list(self.records.values())[-1]
                self.assertEqual(record['path'], path)
                self.assertEqual(record['model'], 'gemini-client')
                self.assertEqual(record['rawBody'], native_body())
                self.assertEqual(record['response'], 'hello')
                self.assertEqual(record['tokens'], 7)
                self.assertEqual(record['status'], 'completed')
                self.assertNotIn('x-goog-api-key', record['protocolHeaders'])
                self.assertNotIn('client-secret-do-not-retain', json.dumps(self.events))
                self.assertNotIn('query-secret', json.dumps(self.events))
                if stream:
                    self.assertEqual(response.content, wire)

    async def test_unfinished_native_stream_is_interrupted(self):
        path = '/v1beta/models/gemini:streamGenerateContent'
        async def operation(request):
            await request.json()
            async def chunks():
                yield ('data: ' + json.dumps(reply(finish=False)) + '\n\n').encode()
            return StreamingResponse(chunks(), media_type='text/event-stream')
        self.route(path, operation)
        await self.start(path)
        self.assertTrue(self.records)
        self.assertEqual(next(iter(self.records.values()))['status'], 'interrupted')

    async def test_native_replacement_cancels_old_attempt_and_keeps_body_and_connection(self):
        started, cancelled = asyncio.Event(), asyncio.Event()
        received = []
        path = '/v1beta/models/gemini-client:generateContent'
        async def operation(request):
            body = await request.json()
            received.append((deepcopy(body), request.url.query))
            if body['contents'][0]['parts'][0]['text'] == 'original':
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return JSONResponse(reply('edited reply'))
        self.route(path, operation)
        original = self.start(path + '?key=query-secret&alt=json')
        await asyncio.wait_for(started.wait(), 2)
        self.assertTrue(self.records, 'Native request must have a live control')
        request_id = next(iter(self.records))
        record = self.records[request_id]
        self.assertTrue(record['replayable'], record.get('replayReason'))
        messages = display_messages(native_body())
        parts = json.loads(messages[1]['content'])
        parts[0]['text'] = 'edited'
        messages[1]['content'] = json.dumps(parts)
        result = await self.monitor.replay(request_id, messages)
        response = await asyncio.wait_for(original, 2)
        self.assertEqual(result['id'], request_id)
        self.assertTrue(cancelled.is_set())
        expected = native_body()
        expected['contents'][0]['parts'][0]['text'] = 'edited'
        self.assertEqual(received[-1], (expected, 'alt=json'))
        self.assertEqual(response.json(), reply('edited reply'))
        self.assertEqual(len(self.records), 1)

    async def test_native_interrupt_cancels_execution(self):
        started, cancelled = asyncio.Event(), asyncio.Event()
        path = '/v1/models/gemini:generateContent'
        async def operation(request):
            await request.json()
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        self.route(path, operation)
        original = self.start(path)
        await asyncio.wait_for(started.wait(), 2)
        self.assertTrue(self.records, 'Native request must be interruptible')
        await asyncio.wait_for(self.monitor.interrupt(next(iter(self.records))), 2)
        self.assertTrue(cancelled.is_set())
        self.assertEqual((await original).status_code, 499)
        self.assertEqual(next(iter(self.records.values()))['status'], 'interrupted')

    async def test_native_stream_output_blocks_edits_but_can_be_interrupted(self):
        started, cancelled = asyncio.Event(), asyncio.Event()
        path = '/v1beta/models/gemini:streamGenerateContent'
        async def operation(request):
            await request.json()
            async def chunks():
                try:
                    yield ('data: ' + json.dumps(reply(finish=False)) + '\n\n').encode()
                    started.set()
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return StreamingResponse(chunks(), media_type='text/event-stream')
        self.route(path, operation)
        original = self.start(path)
        await asyncio.wait_for(started.wait(), 2)
        self.assertTrue(self.records)
        request_id = next(iter(self.records))
        with self.assertRaisesRegex(ValueError, '输出'):
            await self.monitor.replay(request_id, display_messages(native_body()))
        await asyncio.wait_for(self.monitor.interrupt(request_id), 2)
        self.assertTrue(cancelled.is_set())
        response = await original
        self.assertIn('hello', response.text)
        self.assertIn('request_interrupted', response.text)

    async def test_only_exact_native_operations_are_eligible(self):
        async def application(scope, receive, send):
            await receive()
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            await send({'type': 'http.response.body', 'body': b'{}'})
        monitor = RequestMonitor(application, self.emit)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=monitor), base_url='http://local') as client:
            for path in ('/v1beta/models/gemini:countTokens', '/v1/models/gemini:countTokens',
                         '/v1/models/gemini:generateContent/extra', '/v1beta/models/gemini:embedContent',
                         '/v1beta/models/:generateContent', '/v1/models/a/b:generateContent',
                         '/v1alpha/models/gemini:generateContent'):
                await client.post(path, json=native_body())
        self.assertEqual(self.records, {})


class GeminiHookTests(unittest.IsolatedAsyncioTestCase):
    async def test_upstream_native_model_provider_key_and_query_redaction(self):
        secret = 'gemini-upstream-secret-0001'
        providers = [{'id': 'one', 'name': 'Wrong', 'base_url': 'https://shared.test', 'keys': ['other']},
                     {'id': 'two', 'name': 'Gemini', 'base_url': 'https://shared.test', 'keys': [{'key': secret, 'name': 'Gemini account'}]}]
        record = {'model': 'client-model', 'attempts': [], '_emit': lambda *args: None}
        token = current_record.set(record)
        context = current_upstream.set({'model': 'slot-model', 'provider_id': 'two', 'slot': 2})
        try:
            hooks = upstream_hooks(lambda: {'providers': providers})
            request = httpx.Request('POST', 'https://shared.test/v1beta/models/actual-model:generateContent?key=query-secret&alt=json',
                                    json=native_body(), headers={'x-goog-api-key': secret})
            await hooks['request'][0](request)
            self.assertEqual(record['actualModel'], 'actual-model')
            self.assertEqual(record['provider'], 'Gemini')
            self.assertEqual(record['keyName'], 'Gemini account')
            self.assertNotIn(secret, json.dumps(record['attempts']))
            self.assertNotIn('query-secret', json.dumps(record['attempts']))
            self.assertEqual(record['attempts'][0]['slot'], 2)
        finally:
            current_upstream.reset(context)
            current_record.reset(token)

    async def test_fallback_url_has_no_query_credentials(self):
        record = {'model': 'client-model', 'attempts': [], '_emit': lambda *args: None}
        token = current_record.set(record)
        try:
            request = httpx.Request('POST', 'https://unlisted.test/v1/models/gemini:streamGenerateContent?key=private-query&alt=sse', json=native_body())
            await upstream_hooks(lambda: {'providers': []})['request'][0](request)
            self.assertNotIn('private-query', record['baseUrl'])
            self.assertNotIn('key=', record['baseUrl'])
            self.assertIn('alt=sse', record['baseUrl'])
        finally:
            current_record.reset(token)

    async def test_worker_uses_config_model_without_mutating_native_body_and_result_metadata(self):
        from core.forward import base, http_client, message
        record = {'model': 'client', 'attempts': [], '_emit': lambda *args: None}
        body = native_body()
        original = deepcopy(body)
        config = {'model': 'slot-model', 'base_url': 'https://shared.test', 'provider_id': 'p', 'slot': 2}
        attempt = {'id': 'chosen', 'baseUrl': config['base_url'], 'actualModel': 'slot-model', 'providerId': 'p', 'slot': 2,
                   'status': 'running', 'provider': 'Gemini', 'keyName': 'key', 'keyMasked': 'masked', 'routeName': 'direct'}
        record['attempts'].append(attempt)
        response = httpx.Response(200, json=reply(), request=httpx.Request('POST', 'https://shared.test'))
        response.request.extensions['desktop_attempt_id'] = 'chosen'
        async def normal(request, payload, path, observed_config, *args, **kwargs):
            self.assertIs(current_upstream.get(), config)
            self.assertEqual(payload, original)
            return message.NormalResult(response, False, 2, 'p', config['base_url'], 'slot-model')
        with ExitStack() as stack:
            stack.enter_context(patch.object(message, '_message_single_normal', new=normal))
            stack.enter_context(patch.object(http_client, 'http_client', SimpleNamespace(event_hooks={}), create=True))
            for target, name in ((message, '_log_selected_provider'), (message, '_message_single_stream_open'),
                                 (message, 'collect_stream_as_json'), (message, 'stream_generator'), (base, 'stream_generator'),
                                 (http_client.StreamAuditTracker, '_update_counts')):
                stack.enter_context(patch.object(target, name, getattr(target, name)))
            stack.enter_context(patch.dict(http_client._client_options))
            token = current_record.set(record)
            try:
                install_observer_hooks()
                result = await message._message_single_normal(SimpleNamespace(), body, '/v1beta/models/client:generateContent', config)
                self.assertEqual(result.model, 'slot-model')
                self.assertEqual(record.get('_selected'), 'chosen', 'Single-slot normal responses must select the observed result')
                record.pop('_selected', None)
                message._log_selected_provider('test', False, config, body)
                self.assertEqual(record.get('_selected'), 'chosen', 'Selected hook must read config model for native bodies')
                self.assertIsNone(current_upstream.get())
                self.assertEqual(body, original)
            finally:
                current_record.reset(token)

    async def test_worker_logs_redact_native_header_and_query_credentials(self):
        events = []
        handler = EventLog(events.append)
        entry = logging.LogRecord('test', logging.WARNING, __file__, 1,
                                  "request headers={'x-goog-api-key': 'header-secret'} URL=https://upstream.test/v1beta/models/m:generateContent?key=query-secret&alt=json", (), None)
        handler.emit(entry)
        serialized = json.dumps(events)
        self.assertNotIn('header-secret', serialized)
        self.assertNotIn('query-secret', serialized)
        self.assertIn('alt=json', serialized)

    async def test_worker_logs_redact_header_tuple_representations(self):
        events = []
        for headers in ([(b'x-goog-api-key', b'tuple-secret')], [('X-Goog-Api-Key', 'tuple-secret')]):
            entry = logging.LogRecord('test', logging.INFO, __file__, 1, 'headers=%r', (headers,), None)
            EventLog(events.append).emit(entry)
        self.assertNotIn('tuple-secret', json.dumps(events))

    async def test_worker_traceback_and_history_attempt_reasons_redact_native_credentials(self):
        events = []
        record = {'attempts': [{'status': 'running', '_task': id(asyncio.current_task())}]}
        token = current_record.set(record)
        try:
            try:
                raise ValueError('x-goog-api-key: traceback-secret https://upstream.test/?key=traceback-query')
            except ValueError:
                import sys
                entry = logging.LogRecord('test', logging.WARNING, __file__, 1,
                                          'x-goog-api-key=attempt-secret https://upstream.test/?key=attempt-query', (), sys.exc_info())
            EventLog(events.append).emit(entry)
            serialized = json.dumps(events) + json.dumps(record)
            for secret in ('traceback-secret', 'traceback-query', 'attempt-secret', 'attempt-query'):
                self.assertNotIn(secret, serialized)
        finally:
            current_record.reset(token)


if __name__ == '__main__':
    unittest.main()
