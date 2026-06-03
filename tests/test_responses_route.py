import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from fastapi.responses import JSONResponse

import app
from config import PROXY_API_KEY


class FakeRequest:
    def __init__(self, body):
        self._body = body
        self.headers = {}

    async def json(self):
        return self._body


class ResponsesRouteTests(unittest.TestCase):
    def test_responses_forwards_non_stream_payload_to_responses_endpoint(self):
        async def run():
            request_body = {"model": "openai-low", "input": "hello"}
            mapped_payload = {"model": "gpt-test", "input": "hello"}
            response = JSONResponse(content={"id": "resp_1"})

            with (
                patch("app.prepare_openai_body", return_value=(mapped_payload, "gpt-test")) as prepare,
                patch("app.forward_normal", new=AsyncMock(return_value=response)) as forward_normal,
                patch("app.forward_stream", new=AsyncMock()) as forward_stream,
            ):
                result = await app.responses(
                    FakeRequest(request_body),
                    authorization=f"Bearer {PROXY_API_KEY}",
                )

            prepare.assert_called_once_with(request_body)
            forward_normal.assert_awaited_once()
            _, payload, path = forward_normal.await_args.args
            self.assertEqual(payload, mapped_payload)
            self.assertEqual(path, "/v1/responses")
            forward_stream.assert_not_awaited()
            self.assertIs(result, response)

        asyncio.run(run())

    def test_responses_forwards_stream_payload_to_responses_endpoint(self):
        async def run():
            request_body = {"model": "openai-high", "input": "hello", "stream": True}
            mapped_payload = {"model": "gpt-test", "input": "hello", "stream": True}
            response = JSONResponse(content={"ok": True})

            with (
                patch("app.prepare_openai_body", return_value=(mapped_payload, "gpt-test")),
                patch("app.forward_normal", new=AsyncMock()) as forward_normal,
                patch("app.forward_stream", new=AsyncMock(return_value=response)) as forward_stream,
            ):
                result = await app.responses(
                    FakeRequest(request_body),
                    authorization=f"Bearer {PROXY_API_KEY}",
                )

            forward_stream.assert_awaited_once()
            _, payload, path = forward_stream.await_args.args
            self.assertEqual(payload, mapped_payload)
            self.assertEqual(path, "/v1/responses")
            forward_normal.assert_not_awaited()
            self.assertIs(result, response)

        asyncio.run(run())

    def test_responses_rejects_invalid_auth(self):
        async def run():
            with self.assertRaises(HTTPException) as raised:
                await app.responses(FakeRequest({"model": "openai-low", "input": "hello"}), authorization="Bearer bad")

            self.assertEqual(raised.exception.status_code, 401)

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
