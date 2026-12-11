import asyncio
import gc
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from starlette.requests import ClientDisconnect

from core.forward.http_client import (
    AnthropicToolUseStreamDeduplicator,
    StreamIdleTimeout,
    StreamOutputDeadline,
    StreamAuditTracker,
    _extract_sse_text,
    _next_stream_chunk,
    _prefetch_stream_until_output,
    _stream_end_marker,
    _with_stream_usage,
    deduplicate_anthropic_tool_uses,
    stream_generator,
)


class FakeUpstreamContext:
    async def __aexit__(self, exc_type, exc, traceback):
        return False


class FakeResponse:
    def __init__(self, chunks, prefetched=()):
        self._stream_iter = self._iterate(chunks)
        self._prefetched_chunks = list(prefetched)

    @staticmethod
    async def _iterate(chunks):
        for chunk in chunks:
            if isinstance(chunk, tuple):
                delay, value = chunk
                await asyncio.sleep(delay)
                yield value
            else:
                yield chunk


class CleanupProbeStream(httpx.AsyncByteStream):
    def __init__(self, *, release_close=None):
        self.closing = asyncio.Event()
        self.closed = asyncio.Event()
        self.reading = asyncio.Event()
        self.release_close = release_close
        self.close_calls = 0

    async def __aiter__(self):
        yield b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
        self.reading.set()
        await asyncio.Future()

    async def aclose(self):
        self.close_calls += 1
        self.closing.set()
        if self.release_close is not None:
            await self.release_close.wait()
        self.closed.set()


class StreamResponseCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def open_response(self, client):
        request = SimpleNamespace(state=SimpleNamespace(audit_started_at=0))
        context = client.stream('POST', 'https://upstream.test')
        upstream = await context.__aenter__()
        chunks, iterator, _ = await _prefetch_stream_until_output(upstream, request, 'openai')
        upstream._prefetched_chunks, upstream._stream_iter = chunks, iterator
        response = stream_generator(context, upstream, 200, request=request)
        return request, context, upstream, response

    @staticmethod
    async def receive_forever():
        await asyncio.Future()

    async def test_send_disconnect_closes_upstream_before_response_returns(self):
        for failed_message in ('http.response.start', 'http.response.body'):
            with self.subTest(failed_message=failed_message):
                stream = CleanupProbeStream()
                async with httpx.AsyncClient(transport=httpx.MockTransport(
                    lambda request: httpx.Response(200, stream=stream),
                )) as client:
                    _, context, upstream, response = await self.open_response(client)

                    async def send(message):
                        if message['type'] == failed_message:
                            raise OSError('client disconnected')

                    try:
                        with self.assertRaises(ClientDisconnect):
                            await response({'type': 'http', 'asgi': {'spec_version': '2.4'}}, self.receive_forever, send)
                        self.assertTrue(stream.closed.is_set(), 'The request must release its upstream before returning')
                        self.assertEqual(stream.close_calls, 1)
                    finally:
                        await response.body_iterator.aclose()
                        if not upstream.is_closed:
                            await context.__aexit__(None, None, None)

    async def test_asgi_disconnect_while_sending_closes_upstream_without_garbage_collection(self):
        stream, sending = CleanupProbeStream(), asyncio.Event()
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=stream),
        )) as client:
            _, context, upstream, response = await self.open_response(client)

            async def send(message):
                if message['type'] == 'http.response.body':
                    sending.set()
                    await asyncio.Future()

            async def receive():
                await sending.wait()
                return {'type': 'http.disconnect'}

            try:
                await response({'type': 'http', 'asgi': {'spec_version': '2.0'}}, receive, send)
                self.assertTrue(stream.closed.is_set(), 'Disconnect cancellation must close a generator suspended at yield')
                self.assertEqual(stream.close_calls, 1)
            finally:
                await response.body_iterator.aclose()
                if not upstream.is_closed:
                    await context.__aexit__(None, None, None)

    async def test_disconnected_response_cycles_do_not_cause_concurrent_generator_finalizers(self):
        release_close = asyncio.Event()
        stream = CleanupProbeStream(release_close=release_close)
        loop, errors = asyncio.get_running_loop(), []
        old_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda loop, context: errors.append(context))
        async def finish_close():
            await stream.closing.wait()
            # Let both GC finalizers run before releasing a slow upstream close.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            release_close.set()
        closer = asyncio.create_task(finish_close())
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda request: httpx.Response(200, stream=stream),
            )) as client:
                async def disconnected_request():
                    request, _, _, response = await self.open_response(client)
                    # Request/control references can retain a response until cyclic GC runs.
                    request.state.response_owner = response

                    async def send(message):
                        if message['type'] == 'http.response.body':
                            raise OSError('client disconnected')

                    with self.assertRaises(ClientDisconnect):
                        await response({'type': 'http', 'asgi': {'spec_version': '2.4'}}, self.receive_forever, send)

                try:
                    await disconnected_request()
                    gc.collect()
                    await asyncio.wait_for(stream.closed.wait(), 2)
                    await closer
                    for _ in range(5):
                        await asyncio.sleep(0)
                    self.assertFalse(errors, [str(item.get('exception', item.get('message'))) for item in errors])
                    self.assertEqual(stream.close_calls, 1)
                finally:
                    release_close.set()
        finally:
            release_close.set()
            closer.cancel()
            await asyncio.gather(closer, return_exceptions=True)
            loop.set_exception_handler(old_handler)

    async def test_cancellation_during_read_cannot_interrupt_inflight_upstream_close(self):
        release_close = asyncio.Event()
        stream = CleanupProbeStream(release_close=release_close)
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=stream),
        )) as client:
            _, _, _, response = await self.open_response(client)
            await anext(response.body_iterator)
            task = asyncio.create_task(anext(response.body_iterator))
            try:
                await asyncio.wait_for(stream.reading.wait(), 2)
                task.cancel()
                await asyncio.wait_for(stream.closing.wait(), 2)
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done(), 'A second cancellation must not abandon upstream cleanup')
                release_close.set()
                result = (await asyncio.gather(task, return_exceptions=True))[0]
                self.assertIsInstance(result, asyncio.CancelledError)
                self.assertTrue(stream.closed.is_set())
                self.assertEqual(stream.close_calls, 1)
            finally:
                release_close.set()
                await asyncio.gather(task, return_exceptions=True)
                await response.body_iterator.aclose()

    async def test_repeated_cancellation_waits_for_upstream_cleanup_and_preserves_cancellation(self):
        release_close = asyncio.Event()
        stream = CleanupProbeStream(release_close=release_close)
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=stream),
        )) as client:
            _, context, upstream, response = await self.open_response(client)

            async def send(message):
                if message['type'] == 'http.response.body':
                    raise asyncio.CancelledError()

            task = asyncio.create_task(response(
                {'type': 'http', 'asgi': {'spec_version': '2.4'}}, self.receive_forever, send,
            ))
            try:
                await asyncio.wait_for(stream.closing.wait(), .5)
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(task.done(), 'Cancellation must wait until the in-flight close finishes')
                release_close.set()
                result = (await asyncio.gather(task, return_exceptions=True))[0]
                self.assertIsInstance(result, asyncio.CancelledError)
                self.assertTrue(stream.closed.is_set())
                self.assertEqual(stream.close_calls, 1)
            finally:
                release_close.set()
                await asyncio.gather(task, return_exceptions=True)
                await response.body_iterator.aclose()
                if not upstream.is_closed:
                    await context.__aexit__(None, None, None)


class StreamTimeoutHelpersTests(unittest.IsolatedAsyncioTestCase):
    def test_deduplicates_anthropic_normal_tool_uses(self):
        body = {
            "content": [
                {"type": "tool_use", "id": "tool-1", "name": "lookup", "input": {"city": "北京", "unit": "c"}},
                {"type": "text", "text": "继续"},
                {"type": "tool_use", "id": "tool-2", "name": "lookup", "input": {"unit": "c", "city": "北京"}},
                {"type": "tool_use", "id": "tool-3", "name": "search", "input": {"unit": "c", "city": "北京"}},
            ]
        }

        result = json.loads(deduplicate_anthropic_tool_uses(json.dumps(body).encode()))

        self.assertEqual([block.get("id") for block in result["content"] if block["type"] == "tool_use"], ["tool-1", "tool-3"])
        self.assertEqual(result["content"][1], {"type": "text", "text": "继续"})

    def test_deduplicates_anthropic_stream_and_reindexes_following_block(self):
        deduplicator = AnthropicToolUseStreamDeduplicator()
        frames = [
            b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"tool-1","name":"lookup","input":{}}}\n\n',
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\\"city\\":\\"Beijing\\",\\"unit\\":\\"c\\"}"}}\n\n',
            b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n',
            b'event: content_block_start\ndata: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"tool-2","name":"lookup","input":{}}}\n\n',
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\\"unit\\":\\"c\\",\\"city\\":\\"Beijing\\"}"}}\n\n',
            b'event: content_block_stop\ndata: {"type":"content_block_stop","index":1}\n\n',
            b'event: content_block_start\ndata: {"type":"content_block_start","index":2,"content_block":{"type":"text","text":""}}\n\n',
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":2,"delta":{"type":"text_delta","text":"done"}}\n\n',
            b'event: content_block_stop\ndata: {"type":"content_block_stop","index":2}\n\n',
        ]

        output = b"".join(part for frame in frames for part in deduplicator.feed(frame))

        self.assertIn(b'"id":"tool-1"', output)
        self.assertNotIn(b'"id":"tool-2"', output)
        self.assertEqual(output.count(b'"type":"tool_use"'), 1)
        self.assertIn(b'"index":1,"content_block":{"type":"text"', output)
        self.assertIn(b'"index":1,"delta":{"type":"text_delta","text":"done"}', output)

    async def test_prefetch_ignores_metadata_until_real_output(self):
        request = SimpleNamespace(state=SimpleNamespace(
            audit_started_at=0,
            audit_first_token_latency_ms=None,
            audit_token_count=0,
        ))
        response = FakeResponse(chunks=[
            b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n',
            b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n',
            b'data: [DONE]\n\n',
        ])

        chunks, stream_iter, has_output = await _prefetch_stream_until_output(
            response, request, "openai",
        )

        self.assertTrue(has_output)
        self.assertEqual(len(chunks), 2)
        self.assertIn(b"hello", chunks[-1])
        self.assertEqual(await _next_stream_chunk(stream_iter), b"data: [DONE]\n\n")

    async def test_prefetch_rejects_metadata_only_stream(self):
        request = SimpleNamespace(state=SimpleNamespace(
            audit_started_at=0,
            audit_first_token_latency_ms=None,
            audit_token_count=0,
        ))
        response = FakeResponse(chunks=[
            b'event: message_start\ndata: {"type":"message_start","message":{"usage":{"output_tokens":0}}}\n\n',
            b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
        ])

        chunks, _, has_output = await _prefetch_stream_until_output(
            response, request, "anthropic",
        )

        self.assertFalse(has_output)
        self.assertEqual(len(chunks), 2)
        self.assertEqual(request.state.audit_output_tokens, 0)

    def test_metadata_usage_without_model_output_never_counts_as_generated_tokens(self):
        events = [
            {'type': 'message_start', 'message': {'usage': {'input_tokens': 10, 'output_tokens': 731}}},
            {'choices': [{'delta': {'role': 'assistant'}}], 'usage': {'completion_tokens': 421}},
            {'type': 'response.created', 'response': {'usage': {'output_tokens': 819}}},
        ]
        for event in events:
            with self.subTest(event=event):
                request = SimpleNamespace(state=SimpleNamespace(audit_started_at=0))
                tracker = StreamAuditTracker(request, 'anthropic', 10)
                chunk = ('data: ' + json.dumps(event) + '\n\n').encode()
                self.assertEqual(tracker.consume(chunk), 0)
                self.assertFalse(tracker.has_output)
                self.assertEqual(tracker.finish(), 0)
                self.assertEqual(request.state.audit_output_tokens, 0)

    def test_start_metadata_usage_cannot_override_local_generation_count(self):
        from core.token_counter import count_output_tokens

        cases = [
            ('anthropic',
             {'type': 'message_start', 'message': {'usage': {'output_tokens': 731}}},
             {'type': 'content_block_delta', 'delta': {'type': 'text_delta', 'text': 'hello'}},
             {'type': 'message_delta', 'usage': {'output_tokens': 47}}),
            ('openai',
             {'choices': [{'delta': {'role': 'assistant'}}], 'usage': {'completion_tokens': 421}},
             {'choices': [{'delta': {'content': 'hello'}}]},
             {'choices': [], 'usage': {'completion_tokens': 47}}),
            ('openai',
             {'type': 'response.created', 'response': {'usage': {'output_tokens': 819}}},
             {'type': 'response.output_text.delta', 'delta': 'hello'},
             {'type': 'response.completed', 'response': {'usage': {'output_tokens': 47}}}),
        ]
        for api_type, start, output, completed in cases:
            with self.subTest(start=start):
                request = SimpleNamespace(state=SimpleNamespace(audit_started_at=0))
                tracker = StreamAuditTracker(request, api_type)
                tracker.consume(('data: ' + json.dumps(start) + '\n\n').encode())
                count = tracker.consume(('data: ' + json.dumps(output) + '\n\n').encode())
                self.assertEqual(count, count_output_tokens('hello', api_type))
                self.assertEqual(tracker.consume(('data: ' + json.dumps(completed) + '\n\n').encode()), 47)

    async def test_next_stream_chunk_returns_none_after_stream_completion(self):
        async def chunks():
            if False:
                yield b"never"

        self.assertIsNone(await _next_stream_chunk(chunks()))

    async def test_next_stream_chunk_raises_idle_timeout(self):
        async def chunks():
            await asyncio.sleep(1)
            yield b"late"

        with patch("core.forward.http_client.REQUEST_TIMEOUT", 0.001):
            with self.assertRaises(StreamIdleTimeout):
                await _next_stream_chunk(chunks())

    def test_end_markers_match_protocols(self):
        self.assertEqual(b"data: [DONE]\n\n", _stream_end_marker("openai"))
        self.assertIn(b"message_stop", _stream_end_marker("anthropic"))

    async def test_anthropic_stream_progress_grows_and_counts_thinking(self):
        # message_start 的 output_tokens 是占位值，不能压制本地估算，
        # 否则 /v1/messages 全程打不出流式进度日志（思考内容同样计入产出）。
        request = SimpleNamespace(state=SimpleNamespace(
            audit_started_at=0,
            audit_first_token_latency_ms=None,
            audit_token_count=0,
            audit_request_id="anthropic-progress",
        ))
        thinking = "Let me reason carefully about this problem. " * 12
        response = FakeResponse(chunks=[
            b'event: message_start\ndata: {"type":"message_start","message":{"usage":'
            b'{"input_tokens":1,"cache_read_input_tokens":24512,"output_tokens":1}}}\n\n',
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,'
            b'"delta":{"type":"thinking_delta","thinking":"' + thinking.encode() + b'"}}\n\n',
            b'event: message_delta\ndata: {"type":"message_delta",'
            b'"delta":{"stop_reason":"end_turn"},"usage":{"input_tokens":1,"output_tokens":411}}\n\n',
        ])

        progress = []
        with patch("core.forward.http_client.record_usage", new=AsyncMock()):
            with patch(
                "core.forward.http_client._log_stream_token_count",
                side_effect=lambda _req, count: progress.append(count),
            ):
                streaming_response = stream_generator(
                    FakeUpstreamContext(), response, 200, request=request,
                    api_type="anthropic", input_tokens=7,
                )
                async for _chunk in streaming_response.body_iterator:
                    pass

        # 思考内容产生了实时进度，而非停留在 message_start 的占位 1
        self.assertTrue(any(count > 10 for count in progress), progress)
        # 终态仍以上游 message_delta 的权威用量为准
        self.assertEqual(request.state.audit_output_tokens, 411)
        # 入参并入缓存命中部分
        self.assertEqual(request.state.audit_input_tokens, 24513)

    def test_responses_tool_arguments_count_as_generated_output(self):
        line = 'data: {"type":"response.function_call_arguments.delta","delta":"{\\"city\\":\\"Beijing\\"}"}'

        self.assertEqual(_extract_sse_text(line), '{"city":"Beijing"}')

    def test_chat_stream_requests_terminal_usage_chunk(self):
        payload = _with_stream_usage({"model": "gpt-test", "stream": True}, "/v1/chat/completions")

        self.assertEqual(payload["stream_options"], {"include_usage": True})

    async def test_idle_stream_after_data_fails_without_fabricating_completion(self):
        request = SimpleNamespace(state=SimpleNamespace(
            audit_started_at=0,
            audit_first_token_latency_ms=None,
            audit_token_count=0,
            audit_request_id="test-request",
        ))
        response = FakeResponse(
            chunks=[(1, b'data: {"choices":[{"delta":{"content":"late"}}]}\n\n')],
            prefetched=[b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'],
        )
        with patch("core.forward.http_client.REQUEST_TIMEOUT", 0.001), \
             patch("core.forward.http_client.record_usage", new=AsyncMock()) as record_usage:
            streaming_response = stream_generator(
                FakeUpstreamContext(), response, 200, request=request, api_type="openai",
            )
            chunks = []
            with self.assertRaises(StreamIdleTimeout):
                async for chunk in streaming_response.body_iterator:
                    chunks.append(chunk)
            body = b"".join(chunks)

        self.assertIn(b"hello", body)
        self.assertFalse(body.endswith(b"data: [DONE]\n\n"))
        self.assertGreater(request.state.audit_token_count, 0)
        self.assertEqual(request.state.audit_input_tokens, 0)
        self.assertEqual(request.state.audit_output_tokens, request.state.audit_token_count)
        self.assertEqual(request.state.audit_total_tokens, request.state.audit_output_tokens)
        record_usage.assert_awaited_once()

    async def test_idle_stream_after_data_fails_without_anthropic_end_marker(self):
        request = SimpleNamespace(state=SimpleNamespace(
            audit_started_at=0,
            audit_first_token_latency_ms=None,
            audit_token_count=0,
            audit_request_id="test-request",
        ))
        response = FakeResponse(chunks=[(1, b"late")], prefetched=[b"event: ping\ndata: {}\n\n"])
        with patch("core.forward.http_client.REQUEST_TIMEOUT", 0.001), \
             patch("core.forward.http_client.record_usage", new=AsyncMock()):
            streaming_response = stream_generator(
                FakeUpstreamContext(), response, 200, request=request, api_type="anthropic",
            )
            chunks = []
            with self.assertRaises(StreamIdleTimeout):
                async for chunk in streaming_response.body_iterator:
                    chunks.append(chunk)
            body = b"".join(chunks)

        self.assertFalse(body.endswith(_stream_end_marker("anthropic")))

    async def test_responses_tool_call_records_first_output_and_exact_usage(self):
        request = SimpleNamespace(state=SimpleNamespace(
            audit_started_at=0,
            audit_first_token_latency_ms=None,
            audit_token_count=0,
            audit_request_id="tool-request",
        ))
        response = FakeResponse(chunks=[
            b'data: {"type":"response.function_call_arguments.delta","delta":"{\\"query\\":\\"weather\\"}"}\n\n',
            b'data: {"type":"response.completed","response":{"usage":{"input_tokens":120,"output_tokens":10,"total_tokens":130}}}\n\n',
        ])
        with patch("core.forward.http_client.record_usage", new=AsyncMock()) as record_usage:
            streaming_response = stream_generator(
                FakeUpstreamContext(), response, 200, request=request, api_type="openai",
                input_tokens=99,
            )
            body = b"".join([chunk async for chunk in streaming_response.body_iterator])

        self.assertIn(b"response.function_call_arguments.delta", body)
        self.assertIsNotNone(request.state.audit_first_token_latency_ms)
        self.assertEqual(request.state.audit_input_tokens, 120)
        self.assertEqual(request.state.audit_output_tokens, 10)
        self.assertEqual(request.state.audit_total_tokens, 130)
        record_usage.assert_awaited_once_with(130)


class StreamOutputDeadlineTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        # Load the tokenizer before exercising sub-second network deadlines.
        from core.token_counter import count_output_tokens
        count_output_tokens('warm up', 'openai')

    @staticmethod
    def request():
        return SimpleNamespace(state=SimpleNamespace(audit_started_at=time.perf_counter()))

    async def test_expired_deadline_rejects_immediately_buffered_data(self):
        async def buffered():
            yield b': ping\n\n'
        deadline = StreamOutputDeadline(120)
        deadline.expires_at = time.monotonic() - 1
        with self.assertRaises(StreamIdleTimeout):
            await _next_stream_chunk(buffered(), deadline=deadline)

    def test_chat_reasoning_and_tool_output_refresh_deadline(self):
        for delta in ({'reasoning_content': 'thinking'}, {'reasoning': 'thinking'},
                      {'function_call': {'arguments': '{}'}}, {'refusal': 'refused'}):
            with self.subTest(delta=delta):
                deadline = StreamOutputDeadline(120)
                deadline.expires_at = time.monotonic() + 1
                deadline.consume(('data: ' + json.dumps({'choices': [{'delta': delta}]}) + '\n\n').encode())
                self.assertGreater(deadline.remaining(), 100)

    def test_split_utf8_and_multiline_gemini_output_refresh_deadline(self):
        deadline = StreamOutputDeadline(120)
        wire = ('data: {"candidates": [\r\ndata: {"content":{"parts":[{"text":"你好"}]}}]}\r\n\r\n').encode()
        deadline.expires_at = time.monotonic() + 1
        for value in wire:
            deadline.consume(bytes([value]))
        self.assertGreater(deadline.remaining(), 100)

    def test_anthropic_thinking_and_tool_arguments_refresh_deadline(self):
        for delta in ({'type': 'thinking_delta', 'thinking': 'thinking'},
                      {'type': 'input_json_delta', 'partial_json': '{"x":1}'}):
            with self.subTest(delta=delta):
                deadline = StreamOutputDeadline(120)
                deadline.expires_at = time.monotonic() + 1
                deadline.consume(('data: ' + json.dumps({'type': 'content_block_delta', 'delta': delta}) + '\n\n').encode())
                self.assertGreater(deadline.remaining(), 100)

    async def test_network_failure_is_recorded_separately_from_timeout(self):
        class BrokenResponse:
            async def aiter_bytes(self):
                yield b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
                raise httpx.ReadError('connection reset')

        request = self.request()
        with patch('core.forward.http_client.record_usage', new=AsyncMock()) as record_usage:
            streaming = stream_generator(FakeUpstreamContext(), BrokenResponse(), 200, request=request)
            with self.assertRaises(httpx.ReadError):
                async for _chunk in streaming.body_iterator:
                    pass
        self.assertEqual(request.state.audit_stream_status, 502)
        self.assertIn('connection interrupted', request.state.audit_stream_error)
        record_usage.assert_awaited_once()

    async def test_terminal_marker_finishes_without_waiting_for_socket_close(self):
        output = b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
        response = FakeResponse(chunks=[output, b'data: [DONE]\n\n', (1, b': ping\n\n')])
        with patch('core.forward.http_client.record_usage', new=AsyncMock()):
            streaming = stream_generator(FakeUpstreamContext(), response, 200,
                                         request=self.request(), idle_timeout=0.05)
            body = b''.join([chunk async for chunk in streaming.body_iterator])
        self.assertTrue(body.endswith(b'data: [DONE]\n\n'))

    async def test_prefetch_heartbeats_do_not_extend_first_output_deadline(self):
        response = FakeResponse(chunks=[(0.02, b': heartbeat\n\n')] * 8)
        with self.assertRaises(StreamIdleTimeout):
            await _prefetch_stream_until_output(response, self.request(), 'openai', idle_timeout=0.07)

    async def test_continuous_output_can_exceed_configured_total_duration(self):
        output = b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
        response = FakeResponse(chunks=[(0.03, output)] * 6 + [b'data: [DONE]\n\n'])
        request = self.request()
        with patch('core.forward.http_client.record_usage', new=AsyncMock()):
            streaming = stream_generator(FakeUpstreamContext(), response, 200,
                                         request=request, idle_timeout=0.08)
            body = b''.join([chunk async for chunk in streaming.body_iterator])
        self.assertEqual(body.count(b'hello'), 6)

    async def test_prefetch_handoff_keeps_deadline_and_ignores_heartbeats(self):
        output = b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
        response = FakeResponse(chunks=[output] + [(0.025, b': ping\n\n')] * 6)
        request = self.request()
        chunks, iterator, _ = await _prefetch_stream_until_output(
            response, request, 'openai', idle_timeout=0.12,
        )
        response._prefetched_chunks, response._stream_iter = chunks, iterator
        await asyncio.sleep(0.085)
        with patch('core.forward.http_client.record_usage', new=AsyncMock()):
            streaming = stream_generator(FakeUpstreamContext(), response, 200, request=request)
            chunks = []
            with self.assertRaises(StreamIdleTimeout):
                async for chunk in streaming.body_iterator:
                    chunks.append(chunk)
            body = b''.join(chunks)
        self.assertLessEqual(body.count(b': ping'), 2)

    async def test_collect_heartbeats_do_not_extend_output_deadline(self):
        from fastapi import HTTPException
        from core.forward.stream_collect import collect_stream_as_json

        output = b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
        response = FakeResponse(chunks=[output] + [(0.02, b': ping\n\n')] * 8)
        request = self.request()
        chunks, iterator, _ = await _prefetch_stream_until_output(
            response, request, 'openai', idle_timeout=0.07,
        )
        response._prefetched_chunks, response._stream_iter = chunks, iterator
        with patch('core.forward.http_client.REQUEST_TIMEOUT', 0.07):
            with self.assertRaises(HTTPException) as raised:
                await collect_stream_as_json(FakeUpstreamContext(), response,
                                             api_type='openai', path='/v1/chat/completions', request=request)
        self.assertEqual(raised.exception.status_code, 504)


if __name__ == "__main__":
    unittest.main()
