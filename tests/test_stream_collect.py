import time
import unittest
from types import SimpleNamespace

from core.forward.stream_collect import collect_stream_as_json, merge_sse_response


class FakeUpstreamContext:
    def __init__(self):
        self.closed = False

    async def __aexit__(self, exc_type, exc, traceback):
        self.closed = True
        return False


class FakeStreamResponse:
    def __init__(self, prefetched, chunks):
        self._prefetched_chunks = list(prefetched)
        self._stream_iter = self._iterate(chunks)

    @staticmethod
    async def _iterate(chunks):
        for chunk in chunks:
            yield chunk


class StreamCollectTests(unittest.TestCase):
    def test_merges_openai_chat_completion(self):
        chunks = [
            b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","model":"gpt-test","choices":[{"index":0,"delta":{"role":"assistant","content":"Hello"},"finish_reason":null}]}\n\n',
            b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk","model":"gpt-test","choices":[{"index":0,"delta":{"content":" world"},"finish_reason":"stop"}]}\n\n',
            b'data: [DONE]\n\n',
        ]
        result = merge_sse_response(chunks, "openai", "/v1/chat/completions")
        self.assertEqual(result["id"], "chatcmpl-1")
        self.assertEqual(result["choices"][0]["message"]["content"], "Hello world")
        self.assertEqual(result["choices"][0]["finish_reason"], "stop")

    def test_merges_anthropic_message(self):
        chunks = [
            b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg-1","type":"message","role":"assistant","model":"claude-test","usage":{"input_tokens":2,"output_tokens":0}}}\n\n',
            b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n',
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hi"}}\n\n',
            b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":1}}\n\n',
        ]
        result = merge_sse_response(chunks, "anthropic", "/v1/messages")
        self.assertEqual(result["content"], [{"type":"text", "text":"Hi"}])
        self.assertEqual(result["stop_reason"], "end_turn")
        self.assertEqual(result["usage"]["output_tokens"], 1)

    def test_merges_anthropic_tool_input_started_as_object(self):
        chunks = [
            b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg-1","type":"message","role":"assistant"}}\n\n',
            b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"tool-1","name":"lookup","input":{}}}\n\n',
            b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\\"city\\":\\"Beijing\\"}"}}\n\n',
        ]
        result = merge_sse_response(chunks, "anthropic", "/v1/messages")
        self.assertEqual(result["content"][0]["input"], {"city": "Beijing"})

    def test_returns_completed_response_object(self):
        chunks = [
            b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp-1","object":"response","status":"completed","output":[]}}\n\n',
        ]
        result = merge_sse_response(chunks, "openai", "/v1/responses")
        self.assertEqual(result["id"], "resp-1")

    def test_rejects_empty_sse(self):
        self.assertIsNone(merge_sse_response([b"data: [DONE]\n\n"], "openai", "/v1/chat/completions"))


class StreamCollectAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_collect_tracks_first_token_and_all_token_counts(self):
        context = FakeUpstreamContext()
        response = FakeStreamResponse(
            prefetched=[
                b'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"content":"Hello"}}]}\n\n',
            ],
            chunks=[
                b'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"content":" world"},"finish_reason":"stop"}]}\n\n',
                b"data: [DONE]\n\n",
            ],
        )
        request = SimpleNamespace(state=SimpleNamespace(
            audit_started_at=time.perf_counter(),
            audit_first_token_latency_ms=None,
            audit_token_count=0,
        ))

        result = await collect_stream_as_json(
            context,
            response,
            api_type="openai",
            path="/v1/chat/completions",
            request=request,
            input_tokens=9,
        )

        self.assertEqual(result["choices"][0]["message"]["content"], "Hello world")
        self.assertTrue(context.closed)
        self.assertIsNotNone(request.state.audit_first_token_latency_ms)
        self.assertIs(request.state.audit_upstream_stream, True)
        self.assertEqual(request.state.audit_input_tokens, 9)
        self.assertGreater(request.state.audit_output_tokens, 0)
        self.assertEqual(
            request.state.audit_total_tokens,
            request.state.audit_input_tokens + request.state.audit_output_tokens,
        )


if __name__ == "__main__":
    unittest.main()
