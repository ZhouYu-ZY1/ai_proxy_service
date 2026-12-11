import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException, Request

from core.forward import base, message
from core.forward.http_client import StreamIdleTimeout
from core.routes import proxy


CHAT_PATH = '/v1/chat/completions'
OUTPUT = b'data: {"choices":[{"index":0,"delta":{"content":"hello"}}]}\n\n'


def make_request():
    request = Request({'type': 'http', 'method': 'POST', 'path': CHAT_PATH, 'headers': []})
    request.state.audit_started_at = time.perf_counter()
    return request


def slot_config(seconds, retries=1):
    return {'base_url': 'https://upstream.test', 'api_key': 'provider-key', 'slot': 1,
            'provider_id': 'test', 'timeout_seconds': seconds, 'retry_attempts': retries}


class DelayedOutput(httpx.AsyncByteStream):
    def __init__(self, delay):
        self.delay = delay

    async def __aiter__(self):
        await asyncio.sleep(self.delay)
        yield OUTPUT


class TrickleError(httpx.AsyncByteStream):
    def __init__(self):
        self.closed = False
        self.chunks_received = 0

    async def __aiter__(self):
        for _ in range(10):
            await asyncio.sleep(0.01)
            self.chunks_received += 1
            yield b'error '

    async def aclose(self):
        self.closed = True


class MessageTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_error_body_chunks_cannot_extend_slot_timeout(self):
        stream = TrickleError()
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(400, stream=stream))) as client:
            with patch.object(message, 'get_http_client', return_value=client):
                with self.assertRaises(HTTPException) as caught:
                    await message._message_single_stream_open(
                        make_request(), {'stream': True}, CHAT_PATH, slot_config(0.03))
        self.assertEqual(caught.exception.status_code, 504)
        self.assertTrue(stream.closed)

    async def test_error_body_timeout_retries_with_fresh_slot_budget(self):
        stream = TrickleError()
        attempts = []

        def handle(request):
            attempts.append(request)
            return (httpx.Response(400, stream=stream) if len(attempts) == 1 else
                    httpx.Response(200, content=OUTPUT))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with patch.object(message, 'get_http_client', return_value=client), \
                    patch.object(message, '_retry_delay_seconds', return_value=0):
                result = await message._message_single_stream_open(
                    make_request(), {'stream': True}, CHAT_PATH, slot_config(0.03, retries=2))
                await result.upstream_cm.__aexit__(None, None, None)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(result.status, 200)
        self.assertTrue(stream.closed)
        self.assertLess(stream.chunks_received, 10)

    async def test_legacy_error_body_chunks_cannot_extend_request_timeout(self):
        stream = TrickleError()
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(400, stream=stream))) as client:
            with patch.object(base, 'get_http_client', return_value=client), \
                    patch.object(base, 'get_request_base_url_and_key', return_value=('https://upstream.test', 'key')), \
                    patch.object(base, 'REQUEST_TIMEOUT', 0.03), \
                    patch.object(base, 'RETRY_ATTEMPTS', 1), \
                    patch('core.forward.http_client.RETRY_ATTEMPTS', 1):
                with self.assertRaises(HTTPException) as caught:
                    await base.forward_stream(make_request(), {'stream': True}, CHAT_PATH)
        self.assertEqual(caught.exception.status_code, 504)
        self.assertTrue(stream.closed)

    async def test_legacy_error_body_timeout_retries_with_fresh_request_budget(self):
        stream = TrickleError()
        attempts = []

        def handle(request):
            attempts.append(request)
            return (httpx.Response(400, stream=stream) if len(attempts) == 1 else
                    httpx.Response(200, content=OUTPUT))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with patch.object(base, 'get_http_client', return_value=client), \
                    patch.object(base, 'get_request_base_url_and_key', return_value=('https://upstream.test', 'key')), \
                    patch.object(base, 'REQUEST_TIMEOUT', 0.03), \
                    patch.object(base, 'RETRY_ATTEMPTS', 2), \
                    patch('core.forward.http_client.RETRY_ATTEMPTS', 2), \
                    patch.object(base, '_retry_delay_seconds', return_value=0), \
                    patch('core.forward.http_client.record_usage', new=AsyncMock()):
                response = await base.forward_stream(make_request(), {'stream': True}, CHAT_PATH)
                body = b''.join([chunk async for chunk in response.body_iterator])
        self.assertEqual(len(attempts), 2)
        self.assertIn(b'hello', body)
        self.assertTrue(stream.closed)
        self.assertLess(stream.chunks_received, 10)

    async def test_connection_and_first_output_share_slot_budget(self):
        async def handle(request):
            await asyncio.sleep(0.04)
            return httpx.Response(200, stream=DelayedOutput(0.04))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with patch.object(message, 'get_http_client', return_value=client):
                with self.assertRaises(HTTPException) as caught:
                    await message._message_single_stream_open(
                        make_request(), {'stream': True}, CHAT_PATH, slot_config(0.06))
        self.assertEqual(caught.exception.status_code, 504)

    async def test_first_output_wait_uses_slot_timeout(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, stream=DelayedOutput(0.05)))) as client:
            with patch.object(message, 'get_http_client', return_value=client):
                with self.assertRaises(HTTPException) as caught:
                    await message._message_single_stream_open(
                        make_request(), {'stream': True}, CHAT_PATH, slot_config(0.02))
        self.assertEqual(caught.exception.status_code, 504)

    async def test_timeout_error_reports_slot_value(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, content=OUTPUT))) as client:
            with patch.object(message, 'get_http_client', return_value=client), \
                    patch.object(message, '_prefetch_stream_until_output', side_effect=StreamIdleTimeout):
                with self.assertRaises(HTTPException) as caught:
                    await message._message_single_stream_open(
                        make_request(), {'stream': True}, CHAT_PATH, slot_config(120))
        self.assertIn('120', caught.exception.detail)

    async def test_retry_starts_with_full_slot_budget(self):
        attempts = []

        async def handle(request):
            attempts.append(request)
            if len(attempts) == 1:
                await asyncio.sleep(0.05)
            return httpx.Response(200, content=OUTPUT)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            with patch.object(message, 'get_http_client', return_value=client), \
                    patch.object(message, '_retry_delay_seconds', return_value=0):
                result = await message._message_single_stream_open(
                    make_request(), {'stream': True}, CHAT_PATH, slot_config(0.02, retries=2))
                await result.upstream_cm.__aexit__(None, None, None)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(result.status, 200)

    async def test_slow_successful_normal_response_is_returned_without_retry(self):
        client = SimpleNamespace(post=AsyncMock(return_value=httpx.Response(
            200, json={'choices': [{'message': {'content': 'hello'}}]})))
        with patch.object(message, 'get_http_client', return_value=client), \
                patch('time.monotonic', side_effect=[0, 61, 62, 123]), \
                patch.object(message.asyncio, 'sleep', new=AsyncMock()):
            result = await message._message_single_normal(
                make_request(), {}, CHAT_PATH, slot_config(120, retries=2))
        self.assertEqual(client.post.await_count, 1)
        self.assertFalse(result.blocked)

    async def test_legacy_stream_uses_request_timeout_for_first_output(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, stream=DelayedOutput(0.05)))) as client:
            with patch.object(base, 'get_http_client', return_value=client), \
                    patch.object(base, 'get_request_base_url_and_key', return_value=('https://upstream.test', 'key')), \
                    patch.object(base, 'REQUEST_TIMEOUT', 0.02, create=True), \
                    patch.object(base, 'RETRY_ATTEMPTS', 1):
                with self.assertRaises(HTTPException) as caught:
                    await base.forward_stream(make_request(), {'stream': True}, CHAT_PATH)
        self.assertEqual(caught.exception.status_code, 504)

    async def test_legacy_slow_successful_normal_response_is_returned_without_retry(self):
        client = SimpleNamespace(post=AsyncMock(return_value=httpx.Response(
            200, json={'choices': [{'message': {'content': 'hello'}}]})))
        with patch.object(base, 'get_http_client', return_value=client), \
                patch.object(base, 'get_request_base_url_and_key', return_value=('https://upstream.test', 'key')), \
                patch('time.monotonic', side_effect=[0, 61, 62, 123, 124, 185]), \
                patch.object(base.asyncio, 'sleep', new=AsyncMock()), \
                patch.object(base, 'record_usage', new=AsyncMock()):
            response = await base.forward_normal(make_request(), {}, CHAT_PATH)
        self.assertEqual(client.post.await_count, 1)
        self.assertEqual(response.status_code, 200)

    def test_legacy_stream_config_uses_request_timeout_default(self):
        provider = {'id': 'test', 'base_url': 'https://upstream.test', 'keys': ['key']}
        with patch.object(proxy, 'get_active_provider', return_value=provider), \
                patch.object(proxy, 'REQUEST_TIMEOUT', 47, create=True):
            configs = proxy._active_provider_stream_config()
        self.assertEqual(configs[0]['timeout_seconds'], 47)


if __name__ == '__main__':
    unittest.main()
