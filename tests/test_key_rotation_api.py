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
from core.routes import admin, proxy


class KeyRotationAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.root = Path(temporary_directory.name)
        self.enterContext(patch.multiple(
            storage,
            DATA_DIR=self.root,
            DATABASE_PATH=self.root / "test.db",
            CONFIG_JSON_PATH=self.root / "config.json",
            USAGE_JSON_PATH=self.root / "usage.json",
        ))
        storage.initialize_storage()
        provider_key_rotation.sync([])
        self.addCleanup(provider_key_rotation.sync, [])
        self.addCleanup(proxy_manager.reset)

        # Mount real routers without the application's production startup hooks.
        app = FastAPI()
        app.include_router(admin.router)
        app.include_router(proxy.router)
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test.invalid",
            headers={
                "authorization": "Bearer client-test-key",
                "x-api-key": "client-test-key",
                "anthropic-version": "2023-06-01",
            },
            trust_env=False,
        ))
        self.outbound = []
        self.fail_a = False
        upstream = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.MockTransport(self._upstream_response),
            trust_env=False,
        ))
        for module in ("base", "message", "image"):
            self.enterContext(patch(
                f"core.forward.{module}.get_http_client", return_value=upstream,
            ))
        self.base_usage = self.enterContext(patch(
            "core.forward.base.record_usage", new_callable=AsyncMock,
        ))
        self.message_usage = self.enterContext(patch(
            "core.forward.message.record_usage", new_callable=AsyncMock,
        ))
        self.enterContext(patch(
            "core.forward.image._backup_image_response", new_callable=AsyncMock,
        ))
        self.enterContext(patch("core.forward.image._image_tasks", {}))
        self.enterContext(patch("core.forward.auth.PROXY_API_KEY", "client-test-key"))
        # Tokenizer encodings can otherwise download data on a cold machine.
        self.enterContext(patch("core.routes.proxy.count_input_tokens", return_value=5))
        self.enterContext(patch("core.token_counter.count_output_tokens", return_value=2))
        self.enterContext(patch(
            "socket.create_connection", side_effect=AssertionError("Network forbidden"),
        ))
        self.enterContext(patch(
            "socket.socket.connect", side_effect=AssertionError("Network forbidden"),
        ))

    def _config(self, active="A", dual=False):
        slots = [
            {"provider_id": provider, "key_index": 1, "retry_attempts": 1}
            for provider in ("A", "B")
        ] if dual else []
        return {
            "providers": [
                {
                    "id": provider,
                    "name": provider,
                    "base_url": f"https://{provider.lower()}.invalid",
                    "keys": [f"{provider.lower()}1", {"key": f"{provider.lower()}2"}],
                    "active_key_index": 1,
                    "active_message_key_index": 1,
                    "key_rotation_enabled": provider == "A",
                }
                for provider in ("A", "B")
            ],
            "active_provider": active,
            "active_image_provider": active,
            "active_openai_providers": [dict(slot) for slot in slots],
            "active_anthropic_providers": [dict(slot) for slot in slots],
            "active_image_providers": [dict(slot) for slot in slots],
            "message_non_stream_enabled": True,
            "message_concurrent_enabled": False,
            "message_auto_switch_enabled": True,
            "proxies": [{"id": "direct", "type": "direct", "enabled": True}],
        }

    async def _save_config(self, config):
        posted = await self.client.post("/api/config", json=config)
        self.assertEqual(posted.status_code, 200, posted.text)
        fetched = await self.client.get("/api/config")
        self.assertEqual(fetched.status_code, 200, fetched.text)
        self.assertEqual(posted.json(), fetched.json())
        self.assertEqual(fetched.json(), storage.load_config())
        self.assertNotIn("key_rotation_enabled", fetched.json())
        return fetched.json()

    def _upstream_response(self, request):
        self.outbound.append(request)
        self.assertEqual(request.method, "POST")
        self.assertIn(request.url.host, ("a.invalid", "b.invalid"))
        if self.fail_a and request.url.host == "a.invalid":
            return httpx.Response(503, json={"error": {"message": "Synthetic failure"}})
        if request.url.path.startswith("/v1/images/"):
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v1/messages":
            body = {
                "id": "msg-test", "type": "message", "role": "assistant",
                "content": [{"type": "text", "text": "hello"}],
                "usage": {"input_tokens": 5, "output_tokens": 2},
            }
        elif request.url.path == "/v1/responses":
            body = {
                "id": "resp-test", "object": "response", "status": "completed",
                "output": [{"type": "message", "role": "assistant", "content": [
                    {"type": "output_text", "text": "hello"},
                ]}],
                "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
            }
        else:
            self.assertEqual(request.url.path, "/v1/chat/completions")
            body = {
                "id": "chat-test", "object": "chat.completion",
                "choices": [{"message": {"role": "assistant", "content": "hello"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            }
        return httpx.Response(200, json=body)

    def _assert_outbound(self, requests, path, expected):
        self.assertEqual(
            [(request.url.host, request.headers.get("authorization")) for request in requests],
            [(f"{provider.lower()}.invalid", f"Bearer {key}") for provider, key in expected],
        )
        for request, (_, key) in zip(requests, expected):
            self.assertEqual(request.url.path, path)
            if path != "/v1/images/edits":
                self.assertEqual(request.headers.get("x-api-key"), key)
                payload = json.loads(request.content)
                self.assertEqual(payload["model"], "passthrough-test-model")
                self.assertFalse(payload.get("stream", False))

    async def _send_message(self, path):
        payload = {"model": "passthrough-test-model", "stream": False}
        if path == "/v1/responses":
            payload.update(input="hello", max_output_tokens=16)
        else:
            payload.update(messages=[{"role": "user", "content": "hello"}], max_tokens=16)
        response = await self.client.post(path, json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("usage", response.json())

    async def test_config_round_trip_preserves_provider_booleans_not_global_rotation(self):
        config = self._config(dual=True)
        for enabled in (True, False, True):
            with self.subTest(a_enabled=enabled):
                config["providers"][0]["key_rotation_enabled"] = enabled
                saved = await self._save_config(config)
                providers = {provider["id"]: provider for provider in saved["providers"]}
                self.assertIs(providers["A"]["key_rotation_enabled"], enabled)
                self.assertIs(providers["B"]["key_rotation_enabled"], False)
                for provider in providers.values():
                    self.assertEqual(provider["active_key_index"], 1)
                    self.assertEqual(provider["active_message_key_index"], 1)
                for kind in ("openai", "anthropic", "image"):
                    self.assertEqual(
                        [slot["key_index"] for slot in saved[f"active_{kind}_providers"]],
                        [1, 1],
                    )
        self.assertTrue(storage.DATABASE_PATH.is_file())
        self.assertFalse(storage.CONFIG_JSON_PATH.exists())
        self.assertFalse(storage.USAGE_JSON_PATH.exists())
        self.assertEqual(self.outbound, [])

    async def test_config_rejects_non_boolean_without_changing_saved_providers(self):
        saved = await self._save_config(self._config())
        for provider_index in (0, 1):
            for value in ("false", 0, 1, None, [], {}):
                with self.subTest(provider=provider_index, value=value):
                    invalid = self._config()
                    invalid["providers"][provider_index]["key_rotation_enabled"] = value
                    response = await self.client.post("/api/config", json=invalid)
                    self.assertEqual(response.status_code, 400, response.text)
                    fetched = await self.client.get("/api/config")
                    self.assertEqual(fetched.status_code, 200, fetched.text)
                    self.assertEqual(fetched.json(), saved)

    async def _assert_active_provider_fallback(self, path):
        # Empty protocol slots deliberately exercise the legacy active-provider
        # fallback, not the pre-existing single-slot routing behavior.
        for provider, keys in (("A", ["a1", "a2", "a1"]), ("B", ["b2"] * 3)):
            with self.subTest(provider=provider):
                saved = await self._save_config(self._config(active=provider))
                start = len(self.outbound)
                for key in keys:
                    fetched = await self.client.get("/api/config")
                    self.assertEqual(fetched.status_code, 200, fetched.text)
                    self.assertEqual(fetched.json(), saved)
                    before = len(self.outbound)
                    await self._send_message(path)
                    self._assert_outbound(self.outbound[before:], path, [(provider, key)])
                self._assert_outbound(
                    self.outbound[start:], path, [(provider, key) for key in keys],
                )
                self.assertEqual(storage.load_config(), saved)
        self.assertEqual(self.base_usage.await_count, 6)
        self.message_usage.assert_not_awaited()

    async def test_chat_completions_active_provider_fallback(self):
        await self._assert_active_provider_fallback("/v1/chat/completions")

    async def test_responses_active_provider_fallback(self):
        await self._assert_active_provider_fallback("/v1/responses")

    async def test_messages_active_provider_fallback(self):
        await self._assert_active_provider_fallback("/v1/messages")

    async def _assert_two_slot_normal(self, path):
        # A fails once per incoming request so real sequential failover dispatches
        # B too. The slot retry count is configuration, not a selection mock.
        saved = await self._save_config(self._config(active="B", dual=True))
        self.fail_a = True
        for key in ("a1", "a2", "a1"):
            before = len(self.outbound)
            await self._send_message(path)
            self._assert_outbound(self.outbound[before:], path, [("A", key), ("B", "b2")])
        self.assertEqual(storage.load_config(), saved)
        self.assertEqual(self.message_usage.await_count, 3)
        self.base_usage.assert_not_awaited()

    async def test_chat_completions_two_slot_normal(self):
        await self._assert_two_slot_normal("/v1/chat/completions")

    async def test_responses_two_slot_normal(self):
        await self._assert_two_slot_normal("/v1/responses")

    async def test_messages_two_slot_normal(self):
        await self._assert_two_slot_normal("/v1/messages")

    async def _assert_single_configured_slot(self, path):
        config = self._config(active="B")
        slot = {"provider_id": "A", "key_index": 1, "model": "slot-a-model", "retry_attempts": 1}
        config["active_openai_providers"] = [dict(slot)]
        config["active_anthropic_providers"] = [dict(slot)]
        await self._save_config(config)
        for _ in range(2):
            await self._send_message(path)
        self.assertEqual(
            [
                (request.url.host, request.url.path, request.headers.get("authorization"),
                 json.loads(request.content)["model"])
                for request in self.outbound
            ],
            [
                ("a.invalid", path, f"Bearer {key}", "slot-a-model")
                for key in ("a1", "a2")
            ],
            "A configured protocol slot must override legacy active_provider B",
        )
        self.assertEqual([request.headers.get("x-api-key") for request in self.outbound], ["a1", "a2"])

    async def test_chat_completions_single_slot_overrides_legacy_active_provider(self):
        await self._assert_single_configured_slot("/v1/chat/completions")

    async def test_responses_single_slot_overrides_legacy_active_provider(self):
        await self._assert_single_configured_slot("/v1/responses")

    async def test_messages_single_slot_overrides_legacy_active_provider(self):
        await self._assert_single_configured_slot("/v1/messages")

    async def _assert_dual_image_selection(self, path):
        saved = await self._save_config(self._config(active="B", dual=True))
        self.fail_a = True
        for index, key in enumerate(("a1", "a2", "a1")):
            before = len(self.outbound)
            payload = {
                "model": "passthrough-test-model", "prompt": "hello",
                "task_id": f"{self.id()}-{index}",
            }
            if path.endswith("/edits"):
                response = await self.client.post(
                    path, data=payload, files={"image": ("test.png", b"test-image", "image/png")},
                )
            else:
                response = await self.client.post(path, json=payload)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json(), {"data": []})
            requests = self.outbound[before:]
            self._assert_outbound(requests, path, [("A", key), ("B", "b2")])
            for slot, request in enumerate(requests, start=1):
                task_id = f"{payload['task_id']}_{slot}"
                if path.endswith("/edits"):
                    self.assertIn("multipart/form-data; boundary=", request.headers["content-type"])
                    self.assertIn(b"test-image", request.content)
                    self.assertIn(b"passthrough-test-model", request.content)
                    self.assertIn(task_id.encode(), request.content)
                else:
                    self.assertEqual(json.loads(request.content)["task_id"], task_id)
        self.assertEqual(storage.load_config(), saved)

    async def test_image_json_dual_config_selection(self):
        await self._assert_dual_image_selection("/v1/images/generations")

    async def test_image_multipart_dual_config_selection(self):
        await self._assert_dual_image_selection("/v1/images/edits")


if __name__ == "__main__":
    unittest.main()
