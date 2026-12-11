import asyncio
import importlib
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import Request

from core.forward import message
from core.forward.http_client import StreamAuditTracker, _build_forward_headers, _prefetch_stream_until_output, _stream_end_marker, _with_stream_usage
from core.forward.proxy_manager import ProxyRoute
from core.forward.stream_collect import merge_sse_response
from core.token_counter import api_type_from_path, count_input_tokens, count_tokens_from_response, extract_usage_token_counts, resolve_response_token_counts

PATH = '/v1beta/models/gemini-public:generateContent'
STREAM_PATH = '/v1beta/models/gemini-public:streamGenerateContent?alt=sse'


def request(path=PATH):
    req = Request({'type': 'http', 'method': 'POST', 'path': path.split('?')[0], 'headers': [
        (b'authorization', b'Bearer client-secret'), (b'x-api-key', b'client-secret'),
        (b'x-goog-api-key', b'client-google-secret'), (b'content-type', b'application/json'),
    ]})
    req.state.audit_started_at = time.perf_counter()
    return req


def frame(data):
    return ('data: ' + json.dumps(data, ensure_ascii=False) + '\r\n\r\n').encode()


def candidate(parts, **extra):
    return {'candidates': [{'index': 0, 'content': {'role': 'model', 'parts': parts}, **extra}]}


class GeminiHelpersTests(unittest.TestCase):
    def helpers(self):
        try:
            return importlib.import_module('core.forward.gemini')
        except ModuleNotFoundError:
            self.fail('Native Gemini URL/path helpers are missing')

    def test_urls_join_root_version_suffix_and_proxy(self):
        helpers = self.helpers()
        for base, expected in [
            ('https://google.test', 'https://google.test' + PATH),
            ('https://google.test/v1beta/', 'https://google.test' + PATH),
            ('https://google.test/proxy/v1', 'https://google.test/proxy/v1/models/gemini-public:generateContent'),
            ('https://google.test/proxy', 'https://google.test/proxy' + PATH),
        ]:
            with self.subTest(base=base):
                self.assertEqual(helpers.build_gemini_url(base, PATH), expected)
        route = ProxyRoute('gateway', 'gateway', None, url_gateway='https://gateway.test/proxy')
        target = helpers.build_gemini_url('https://google.test/v1beta', STREAM_PATH, route)
        self.assertEqual(parse_qs(urlsplit(target).query)['target'], ['https://google.test' + STREAM_PATH])

    def test_paths_recognize_and_replace_model_preserving_operation_query(self):
        helpers = self.helpers()
        self.assertTrue(helpers.is_gemini_path(PATH))
        self.assertTrue(helpers.is_gemini_path('/v1/models/name:streamGenerateContent'))
        for path in ('/v1/chat/completions', '/v1beta/models', '/v1beta/models/x:countTokens', '/other/models/x:generateContent'):
            self.assertFalse(helpers.is_gemini_path(path), path)
        self.assertEqual(helpers.gemini_model_from_path(PATH), 'gemini-public')
        self.assertEqual(helpers.resolve_gemini_path(STREAM_PATH, 'models/gemini-actual'), '/v1beta/models/gemini-actual:streamGenerateContent?alt=sse')
        self.assertEqual(helpers.resolve_gemini_path(PATH, ''), PATH)
        self.assertEqual(api_type_from_path(STREAM_PATH), 'gemini')

    def test_headers_strip_client_google_key_for_every_protocol(self):
        headers = _build_forward_headers(request('/v1/chat/completions'), 'provider-secret')
        self.assertNotIn('x-goog-api-key', headers)
        self.assertEqual(headers['authorization'], 'Bearer provider-secret')

    def test_gemini_headers_use_only_google_key_and_gateway_auth(self):
        route = ProxyRoute('gateway', 'gateway', None, url_gateway='https://gateway.test', url_auth_token='gateway-secret')
        headers = _build_forward_headers(request(), 'provider-secret', route=route)
        self.assertEqual(headers.get('x-goog-api-key'), 'provider-secret')
        self.assertNotIn('authorization', headers)
        self.assertNotIn('x-api-key', headers)
        self.assertEqual(headers['x-proxy-key'], 'gateway-secret')
        explicit = _build_forward_headers(request('/unrelated'), 'provider-secret', api_type='gemini')
        self.assertEqual(explicit['x-goog-api-key'], 'provider-secret')
        self.assertEqual(_with_stream_usage({'contents': []}, STREAM_PATH), {'contents': []})
        self.assertEqual(_stream_end_marker('gemini'), b'')


class GeminiUsageTests(unittest.TestCase):
    def test_native_usage_preserves_total_including_thoughts_and_zero_output(self):
        data = {'usageMetadata': {'promptTokenCount': 20, 'candidatesTokenCount': 3, 'thoughtsTokenCount': 11, 'totalTokenCount': 34}}
        self.assertEqual(extract_usage_token_counts(data), (20, 3, 34))
        self.assertEqual(resolve_response_token_counts(json.dumps(data), 'gemini', 5), (20, 3, 34))
        blocked = {'promptFeedback': {'blockReason': 'SAFETY'}, 'usageMetadata': {'promptTokenCount': 20, 'candidatesTokenCount': 0, 'totalTokenCount': 31}}
        self.assertEqual(resolve_response_token_counts(json.dumps(blocked), 'gemini'), (20, 0, 31))

    def test_local_fallback_counts_text_tools_but_excludes_inline_base64(self):
        prompt = {'contents': [{'parts': [{'text': 'hello'}, {'inlineData': {'mimeType': 'image/png', 'data': 'abc'}}]}]}
        large = json.loads(json.dumps(prompt))
        large['contents'][0]['parts'][1]['inlineData']['data'] *= 10000
        self.assertEqual(count_input_tokens(prompt, 'gemini'), count_input_tokens(large, 'gemini'))
        self.assertGreater(count_tokens_from_response(json.dumps(candidate([{'text': 'Hello'}])), 'gemini'), 0)
        self.assertGreater(count_tokens_from_response(json.dumps(candidate([{'functionCall': {'name': 'lookup', 'args': {'id': 7}}}])), 'gemini'), 0)
        self.assertEqual(count_tokens_from_response(json.dumps(candidate([{'inlineData': {'data': 'abc' * 10000}, 'thoughtSignature': 'secret'}])), 'gemini'), 0)

    def test_audit_handles_split_utf8_tools_and_exact_total(self):
        req = request()
        tracker = StreamAuditTracker(req, 'gemini', 99)
        wire = frame(candidate([{'text': '你好'}])) + frame({'usageMetadata': {'promptTokenCount': 20, 'candidatesTokenCount': 3, 'totalTokenCount': 34}})
        for value in wire:
            tracker.consume(bytes([value]))
        tracker.finish()
        self.assertEqual(tracker.output_text, '你好')
        self.assertTrue(tracker.has_output)
        self.assertIsNotNone(req.state.audit_first_token_latency_ms)
        self.assertEqual((req.state.audit_input_tokens, req.state.audit_output_tokens, req.state.audit_total_tokens), (20, 3, 34))
        tool_tracker = StreamAuditTracker(request(), 'gemini')
        tool_tracker.consume(frame(candidate([{'functionCall': {'name': 'lookup', 'args': {}}}])))
        self.assertTrue(tool_tracker.has_output)

    def test_merge_preserves_candidate_indexes_part_boundaries_signatures_and_metadata(self):
        events = [
            {'responseId': 'r1', 'modelVersion': 'gemini-v', 'candidates': [
                {'index': 1, 'content': {'role': 'model', 'parts': [{'text': 'other'}]}},
                {'index': 0, 'content': {'role': 'model', 'parts': [{'text': 'think', 'thought': True}, {'text': 'Hello'}]}},
            ]},
            {'candidates': [{'index': 0, 'content': {'parts': [{'text': ' world'}, {'functionCall': {'name': 'lookup', 'args': {'id': 7}}, 'thoughtSignature': 'signed'}]}, 'finishReason': 'STOP', 'safetyRatings': [{'category': 'SAFE'}]}], 'usageMetadata': {'promptTokenCount': 20, 'candidatesTokenCount': 3, 'totalTokenCount': 34}},
        ]
        merged = merge_sse_response([frame(item) for item in events], 'gemini', STREAM_PATH)
        self.assertIsNotNone(merged)
        self.assertEqual(merged['responseId'], 'r1')
        self.assertEqual(merged['usageMetadata'], events[-1]['usageMetadata'])
        self.assertEqual([item['index'] for item in merged['candidates']], [0, 1])
        first = merged['candidates'][0]
        self.assertEqual(first['content']['parts'], [{'text': 'think', 'thought': True}, {'text': 'Hello world'}, events[-1]['candidates'][0]['content']['parts'][-1]])
        self.assertEqual(first['safetyRatings'], [{'category': 'SAFE'}])
        self.assertEqual(first['finishReason'], 'STOP')

    def test_multiline_sse_data_survives_incremental_crlf_framing(self):
        wire = ('data: {"candidates": [\r\n'
                'data: {"content":{"parts":[{"text":"你好"}]}}]}\r\n\r\n').encode()
        tracker = StreamAuditTracker(request(), 'gemini')
        for value in wire:
            tracker.consume(bytes([value]))
        tracker.finish()
        self.assertTrue(tracker.has_output)
        self.assertEqual(tracker.output_text, '你好')

    def test_merge_accepts_prompt_block_without_candidates(self):
        blocked = {'promptFeedback': {'blockReason': 'SAFETY'}, 'usageMetadata': {'promptTokenCount': 7, 'totalTokenCount': 7}}
        self.assertEqual(merge_sse_response([frame(blocked)], 'gemini', STREAM_PATH), blocked)


class GeminiTransportTests(unittest.IsolatedAsyncioTestCase):
    def config(self, **kwargs):
        return {'base_url': 'https://google.test/v1beta', 'api_key': 'provider-secret', 'model': 'gemini-actual', 'retry_attempts': 2, 'slot': 1, **kwargs}

    async def test_normal_native_body_and_mapped_model_path_are_used(self):
        calls = []
        body = candidate([{'text': 'Hello'}])
        def handle(req):
            calls.append(req)
            return httpx.Response(200, json=body)
        payload = {'contents': [{'role': 'user', 'parts': [{'text': 'Hi'}]}], 'generationConfig': {'temperature': .2}}
        req = request()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with patch.object(message, 'get_http_client', return_value=client), patch.object(message, 'record_usage', new=AsyncMock()):
                response = await message.forward_message_normal(req, [payload], PATH, [self.config()])
        self.assertEqual(json.loads(response.body), body)
        self.assertEqual(len(calls), 1)
        self.assertEqual(str(calls[0].url), 'https://google.test/v1beta/models/gemini-actual:generateContent')
        self.assertEqual(json.loads(calls[0].content), payload)
        self.assertEqual(calls[0].headers.get('x-goog-api-key'), 'provider-secret')
        self.assertNotIn('authorization', calls[0].headers)
        self.assertEqual(req.state.audit_model, 'gemini-actual')
        self.assertGreater(req.state.audit_output_tokens, 0)

    async def test_normal_prompt_block_and_terminal_empty_candidate_are_not_retried(self):
        for body in ({'promptFeedback': {'blockReason': 'SAFETY'}}, candidate([], finishReason='STOP')):
            client = SimpleNamespace(post=AsyncMock(return_value=httpx.Response(200, json=body)))
            with patch.object(message, 'get_http_client', return_value=client), patch.object(message.asyncio, 'sleep', new=AsyncMock()):
                result = await message._message_single_normal(request(), {}, PATH, self.config())
            self.assertFalse(result.blocked)
            self.assertEqual(client.post.await_count, 1)
            self.assertEqual(result.model, 'gemini-actual')

    async def test_stream_native_passthrough_terminal_empty_and_override_path(self):
        for body in (candidate([{'text': 'Hello'}]), {'promptFeedback': {'blockReason': 'SAFETY'}}, candidate([], finishReason='STOP')):
            calls = []
            wire = frame(body)
            def handle(req):
                calls.append(req)
                return httpx.Response(200, content=wire, headers={'content-type': 'text/event-stream'})
            req = request(STREAM_PATH)
            payload = {'contents': []}
            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                with patch.object(message, 'get_http_client', return_value=client), patch.object(message.asyncio, 'sleep', new=AsyncMock()), patch('core.forward.http_client.record_usage', new=AsyncMock()):
                    response = await message.forward_message_stream(req, [payload], PATH, [self.config(request_path='/v1/models/gemini-actual:streamGenerateContent?alt=sse')], api_type='gemini')
                    forwarded = b''.join([chunk async for chunk in response.body_iterator])
            self.assertEqual(forwarded, wire)
            self.assertEqual(len(calls), 1)
            self.assertEqual(str(calls[0].url), 'https://google.test/v1beta/models/gemini-actual:streamGenerateContent?alt=sse')
            self.assertEqual(json.loads(calls[0].content), payload)
            self.assertEqual(req.state.audit_model, 'gemini-actual')

    async def test_stream_as_normal_merges_and_preserves_usage(self):
        wire = frame(candidate([{'text': 'Hi'}])) + frame({'usageMetadata': {'promptTokenCount': 20, 'candidatesTokenCount': 3, 'totalTokenCount': 34}})
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=wire))) as client:
            req = request(STREAM_PATH)
            with patch.object(message, 'get_http_client', return_value=client), patch.object(message, 'record_usage', new=AsyncMock()):
                response = await message.forward_message_stream_as_normal(req, [{'contents': []}], STREAM_PATH, [self.config()])
        self.assertEqual(json.loads(response.body)['candidates'][0]['content']['parts'], [{'text': 'Hi'}])
        self.assertEqual(req.state.audit_total_tokens, 34)

    async def test_concurrent_primary_failure_waits_for_delayed_native_backup(self):
        for failure in ('timeout', 'empty'):
            with self.subTest(failure=failure):
                primary_failed = asyncio.Event()
                calls = []
                wire = frame(candidate([{'text': 'Backup reply'}], finishReason='STOP'))

                async def handle(upstream_request):
                    calls.append(upstream_request.url.path)
                    if 'primary' in upstream_request.url.path:
                        primary_failed.set()
                        if failure == 'timeout':
                            raise httpx.ReadTimeout('primary timed out', request=upstream_request)
                        return httpx.Response(200, content=b'')
                    await primary_failed.wait()
                    await asyncio.sleep(0.01)
                    return httpx.Response(200, content=wire, headers={'content-type': 'text/event-stream'})

                configs = [self.config(model='gemini-primary', retry_attempts=1), self.config(slot=2, model='gemini-backup', retry_attempts=1)]
                req = request(STREAM_PATH)
                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    with patch.object(message, 'get_http_client', return_value=client), patch.object(message, 'is_message_concurrent_enabled', return_value=True), patch.object(message, 'is_message_auto_switch_enabled', return_value=False), patch('core.forward.http_client.record_usage', new=AsyncMock()):
                        response = await message.forward_message_stream(req, [{'contents': []}] * 2, STREAM_PATH, configs, api_type='gemini')
                        forwarded = b''.join([chunk async for chunk in response.body_iterator])
                self.assertEqual(forwarded, wire)
                self.assertEqual(len(calls), 2)
                self.assertEqual(req.state.audit_model, 'gemini-backup')

    async def test_concurrent_all_failed_preserves_native_error_over_later_timeout(self):
        error = {'error': {'code': 429, 'message': 'quota', 'status': 'RESOURCE_EXHAUSTED'}}
        for slots in (2, 3):
            with self.subTest(slots=slots):
                async def handle(upstream_request):
                    if 'primary' in upstream_request.url.path:
                        return httpx.Response(429, json=error)
                    await asyncio.sleep(0.01)
                    raise httpx.ReadTimeout('slot timed out', request=upstream_request)

                configs = [self.config(model='gemini-primary', retry_attempts=1)] + [self.config(slot=slot, model=f'gemini-backup-{slot}', retry_attempts=1) for slot in range(2, slots + 1)]
                async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                    with patch.object(message, 'get_http_client', return_value=client), patch.object(message, 'is_message_concurrent_enabled', return_value=True), patch.object(message, 'is_message_auto_switch_enabled', return_value=True):
                        response = await message.forward_message_stream(request(STREAM_PATH), [{'contents': []}] * slots, STREAM_PATH, configs, api_type='gemini')
                self.assertEqual(response.status_code, 429)
                self.assertEqual(json.loads(response.body), error)

    async def test_concurrent_repeated_cancellation_finishes_all_stream_cleanup(self):
        close_started = asyncio.Event()
        release_close = asyncio.Event()

        class Context:
            closed = False

            async def __aexit__(self, *args):
                close_started.set()
                await release_close.wait()
                self.closed = True

        contexts = [Context(), Context()]

        async def opened(req, payload, path, config):
            index = config['slot'] - 1
            return message.StreamResult(contexts[index], None, 200, index + 1, '', '', 'gemini')

        with patch.object(message, '_message_single_stream_open', side_effect=opened):
            task = asyncio.create_task(message._strategy_concurrent_stream(
                request(STREAM_PATH), [{}, {}], STREAM_PATH,
                [self.config(slot=1), self.config(slot=2)], api_type='gemini'))
            await asyncio.wait_for(close_started.wait(), 1)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.sleep(0)
            release_close.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(all(context.closed for context in contexts))

    async def test_native_stream_error_body_and_status_survive_slot_failures(self):
        error = {'error': {'code': 429, 'message': 'quota', 'status': 'RESOURCE_EXHAUSTED'}}
        for configs in ([self.config(retry_attempts=1)], [self.config(retry_attempts=1), self.config(slot=2, retry_attempts=1)]):
            async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(429, json=error))) as client:
                with patch.object(message, 'get_http_client', return_value=client), patch.object(message, 'is_message_auto_switch_enabled', return_value=True), patch.object(message, 'is_message_concurrent_enabled', return_value=False):
                    response = await message.forward_message_stream(request(STREAM_PATH), [{'contents': []}] * len(configs), STREAM_PATH, configs, api_type='gemini')
            self.assertEqual(response.status_code, 429)
            self.assertEqual(json.loads(response.body), error)

    async def test_native_aggregation_error_keeps_upstream_body(self):
        error = {'error': {'code': 429, 'message': 'quota', 'status': 'RESOURCE_EXHAUSTED'}}
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(429, json=error))) as client:
            with patch.object(message, 'get_http_client', return_value=client):
                response = await message.forward_message_stream_as_normal(request(STREAM_PATH), [{'contents': []}], STREAM_PATH, [self.config(retry_attempts=1)], api_type='gemini')
        self.assertEqual(response.status_code, 429)
        self.assertEqual(json.loads(response.body), error)

    async def test_normal_native_inline_image_is_output_without_local_tokens(self):
        body = candidate([{'inlineData': {'mimeType': 'image/png', 'data': 'abc'}}])
        client = SimpleNamespace(post=AsyncMock(return_value=httpx.Response(200, json=body)))
        with patch.object(message, 'get_http_client', return_value=client), patch.object(message.asyncio, 'sleep', new=AsyncMock()):
            result = await message._message_single_normal(request(), {}, PATH, self.config())
        self.assertFalse(result.blocked)
        self.assertEqual(client.post.await_count, 1)

    async def test_prefetch_accepts_terminal_empty_without_claiming_output_latency(self):
        wire = frame({'promptFeedback': {'blockReason': 'SAFETY'}})
        async def chunks():
            yield wire
        req = request()
        _, _, accepted = await _prefetch_stream_until_output(SimpleNamespace(_stream_iter=chunks()), req, 'gemini')
        self.assertTrue(accepted)
        self.assertIsNone(getattr(req.state, 'audit_first_token_latency_ms', None))


if __name__ == '__main__':
    unittest.main()
