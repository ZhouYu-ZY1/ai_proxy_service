import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from core.forward.http_client import (
    AnthropicToolUseStreamDeduplicator,
    STREAM_IDLE_TIMEOUT_SECONDS,
    StreamIdleTimeout,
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

        with patch("core.forward.http_client.STREAM_IDLE_TIMEOUT_SECONDS", 0.001):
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

    async def test_idle_stream_after_data_returns_openai_end_marker(self):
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
        with patch("core.forward.http_client.STREAM_IDLE_TIMEOUT_SECONDS", 0.001), \
             patch("core.forward.http_client.record_usage", new=AsyncMock()) as record_usage:
            streaming_response = stream_generator(
                FakeUpstreamContext(), response, 200, request=request, api_type="openai",
            )
            body = b"".join([chunk async for chunk in streaming_response.body_iterator])

        self.assertIn(b"hello", body)
        self.assertTrue(body.endswith(b"data: [DONE]\n\n"))
        self.assertGreater(request.state.audit_token_count, 0)
        self.assertEqual(request.state.audit_input_tokens, 0)
        self.assertEqual(request.state.audit_output_tokens, request.state.audit_token_count)
        self.assertEqual(request.state.audit_total_tokens, request.state.audit_output_tokens)
        record_usage.assert_awaited_once()

    async def test_idle_stream_after_data_returns_anthropic_end_marker(self):
        request = SimpleNamespace(state=SimpleNamespace(
            audit_started_at=0,
            audit_first_token_latency_ms=None,
            audit_token_count=0,
            audit_request_id="test-request",
        ))
        response = FakeResponse(chunks=[(1, b"late")], prefetched=[b"event: ping\ndata: {}\n\n"])
        with patch("core.forward.http_client.STREAM_IDLE_TIMEOUT_SECONDS", 0.001), \
             patch("core.forward.http_client.record_usage", new=AsyncMock()):
            streaming_response = stream_generator(
                FakeUpstreamContext(), response, 200, request=request, api_type="anthropic",
            )
            body = b"".join([chunk async for chunk in streaming_response.body_iterator])

        self.assertTrue(body.endswith(_stream_end_marker("anthropic")))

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


if __name__ == "__main__":
    unittest.main()
