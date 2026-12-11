import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import HTTPException

from core import storage
from core.forward.base import forward_normal
from core.routes.proxy import _set_audit_request_metadata


class RequestAuditStorageTests(unittest.TestCase):
    def test_existing_audit_table_gets_new_nullable_columns(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute(
            """CREATE TABLE request_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                request_id TEXT NOT NULL,
                model TEXT NOT NULL DEFAULT 'unknown',
                status_code INTEGER NOT NULL,
                latency_ms INTEGER NOT NULL DEFAULT 0,
                first_token_latency_ms INTEGER,
                total_latency_ms INTEGER NOT NULL DEFAULT 0,
                token_count INTEGER NOT NULL DEFAULT 0,
                error_summary TEXT NOT NULL DEFAULT ''
            )"""
        )

        storage._create_schema(connection)

        columns = {row["name"] for row in connection.execute("PRAGMA table_info(request_audit)")}
        self.assertTrue({
            "input_tokens", "output_tokens", "total_tokens",
            "client_stream", "upstream_stream",
        }.issubset(columns))

    def test_audit_round_trip_returns_token_counts_and_boolean_modes(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            data_dir = Path(temp_dir)
            with patch.multiple(
                storage,
                DATA_DIR=data_dir,
                DATABASE_PATH=data_dir / "audit.db",
                CONFIG_JSON_PATH=data_dir / "config.json",
                USAGE_JSON_PATH=data_dir / "usage.json",
            ):
                storage.initialize_storage()
                storage.record_request_audit(
                    request_id="req-1",
                    model="gpt-test",
                    status_code=200,
                    first_token_latency_ms=25,
                    total_latency_ms=80,
                    input_tokens=12,
                    output_tokens=8,
                    total_tokens=20,
                    client_stream=False,
                    upstream_stream=True,
                )
                result = storage.load_usage_stability(None, None)

        row = result["requests"][0]
        self.assertEqual((row["input_tokens"], row["output_tokens"], row["total_tokens"]), (12, 8, 20))
        self.assertIs(row["client_stream"], False)
        self.assertIs(row["upstream_stream"], True)


class RequestAuditForwardingTests(unittest.IsolatedAsyncioTestCase):
    async def test_stream_failure_audit_preserves_timeout_and_network_reason(self):
        from app import audit_proxy_request

        for status, reason in ((504, 'Upstream stream timed out after 120s without model output'),
                               (502, 'Upstream stream connection interrupted (ReadError)')):
            with self.subTest(status=status):
                request = SimpleNamespace(method='POST', headers={},
                                          url=SimpleNamespace(path='/v1/chat/completions'),
                                          state=SimpleNamespace())

                async def interrupted_body():
                    request.state.audit_stream_status = status
                    request.state.audit_stream_error = reason
                    raise RuntimeError('stream interrupted')
                    yield b''

                response = SimpleNamespace(status_code=200, headers={}, body_iterator=interrupted_body())
                with patch('app.record_request_audit', new=AsyncMock()) as record:
                    result = await audit_proxy_request(request, AsyncMock(return_value=response))
                    with self.assertRaises(RuntimeError):
                        async for _chunk in result.body_iterator:
                            pass
                self.assertEqual(record.await_args.kwargs['status_code'], status)
                self.assertEqual(record.await_args.kwargs['error_summary'], reason)

    def test_client_stream_mode_and_input_tokens_come_from_original_request(self):
        request = SimpleNamespace(state=SimpleNamespace())

        _set_audit_request_metadata(request, {"stream": True}, 17)

        self.assertIs(request.state.audit_client_stream, True)
        self.assertEqual(request.state.audit_input_tokens, 17)

    async def test_normal_forward_records_non_stream_mode_and_all_token_counts(self):
        request = SimpleNamespace(headers={}, state=SimpleNamespace())
        upstream_response = httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "hello world"}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 4, "total_tokens": 15},
            },
        )
        client = SimpleNamespace(post=AsyncMock(return_value=upstream_response))

        with patch("core.forward.base.get_http_client", return_value=client), \
             patch("core.forward.base.record_usage", new=AsyncMock()) as record_usage:
            response = await forward_normal(
                request,
                {"model": "gpt-test", "messages": []},
                "/v1/chat/completions",
                input_tokens=7,
                getter=lambda: ("https://upstream.example", "test-key"),
            )

        self.assertEqual(response.status_code, 200)
        self.assertIs(request.state.audit_upstream_stream, False)
        self.assertEqual(request.state.audit_input_tokens, 11)
        self.assertEqual(request.state.audit_output_tokens, 4)
        self.assertEqual(request.state.audit_total_tokens, 15)
        record_usage.assert_awaited_once_with(15)

    async def test_normal_forward_retries_zero_output_then_succeeds(self):
        request = SimpleNamespace(headers={}, state=SimpleNamespace())
        empty_response = httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": ""}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 0, "total_tokens": 5},
            },
        )
        success_response = httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "hello"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            },
        )
        client = SimpleNamespace(post=AsyncMock(side_effect=[empty_response, success_response]))

        with patch("core.forward.base.get_http_client", return_value=client), \
             patch("core.forward.base.asyncio.sleep", new=AsyncMock()), \
             patch("core.forward.base.record_usage", new=AsyncMock()) as record_usage:
            response = await forward_normal(
                request,
                {"model": "gpt-test", "messages": []},
                "/v1/chat/completions",
                getter=lambda: ("https://upstream.example", "test-key"),
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.post.await_count, 2)
        self.assertEqual(request.state.audit_output_tokens, 2)
        record_usage.assert_awaited_once_with(7)

    async def test_normal_forward_returns_502_after_all_zero_output_attempts(self):
        request = SimpleNamespace(headers={}, state=SimpleNamespace())
        empty_response = httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": ""}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 0, "total_tokens": 5},
            },
        )
        client = SimpleNamespace(post=AsyncMock(return_value=empty_response))

        with patch("core.forward.base.RETRY_ATTEMPTS", 3), \
             patch("core.forward.base.get_http_client", return_value=client), \
             patch("core.forward.base.asyncio.sleep", new=AsyncMock()), \
             patch("core.forward.base.record_usage", new=AsyncMock()) as record_usage:
            with self.assertRaises(HTTPException) as raised:
                await forward_normal(
                    request,
                    {"model": "gpt-test", "messages": []},
                    "/v1/chat/completions",
                    getter=lambda: ("https://upstream.example", "test-key"),
                )

        self.assertEqual(raised.exception.status_code, 502)
        self.assertEqual(client.post.await_count, 3)
        record_usage.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
