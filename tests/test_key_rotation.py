import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import tempfile

import httpx
from fastapi import HTTPException

from core import config_manager, storage
from core.forward.base import forward_normal, forward_stream
from core.forward.image import forward_image_normal, forward_image_form
from core.forward.message import _message_single_normal, _message_single_stream_open
from core.forward.proxy_manager import ProxyRoute
from core.routes.admin import update_config
from core.routes.proxy import _active_provider_stream_config, _forward_chat_with_proxy


def make_request():
    return SimpleNamespace(headers={}, state=SimpleNamespace())


def make_provider(provider_id="rotation-test", **settings):
    return {
        "id": provider_id, "name": provider_id,
        "base_url": "https://upstream.example", "keys": ["key-a", {"key": "key-b", "remark": "second"}, "key-c"],
        "active_key_index": 2, "key_rotation_enabled": True, **settings,
    }


def success_response():
    return httpx.Response(200, json={
        "choices": [{"message": {"content": "hello"}}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
    })


class KeyRotationForwardingTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_provider_rotates_in_list_order_and_wraps(self):
        provider = make_provider(self.id())
        client = SimpleNamespace(post=AsyncMock(side_effect=lambda *a, **kw: success_response()))
        with patch("core.config_manager.get_active_provider", return_value=provider), \
             patch("core.forward.base.get_http_client", return_value=client), \
             patch("core.forward.base.record_usage", new=AsyncMock()):
            for _ in range(4):
                await forward_normal(make_request(), {}, "/v1/chat/completions")
        self.assertEqual([httpx.Headers(c.kwargs["headers"])["Authorization"] for c in client.post.call_args_list],
                         ["Bearer key-a", "Bearer key-b", "Bearer key-c", "Bearer key-a"])

    async def test_retries_and_proxy_failover_reuse_request_key(self):
        provider = make_provider(self.id())
        request = make_request()
        client = SimpleNamespace(post=AsyncMock(side_effect=[httpx.Response(503)] * 3 + [success_response(), success_response()]))
        routes = [ProxyRoute("one", "one", None), ProxyRoute("two", "two", None)]
        with patch("core.config_manager.get_active_provider", return_value=provider), \
             patch("core.forward.base.get_http_client", return_value=client), \
             patch("core.forward.base.asyncio.sleep", new=AsyncMock()), \
             patch("core.forward.base.record_usage", new=AsyncMock()), \
             patch("core.routes.proxy.proxy_manager.candidates", return_value=routes):
            await _forward_chat_with_proxy(request, lambda: forward_normal(request, {}, "/v1/chat/completions"))
            await forward_normal(make_request(), {}, "/v1/chat/completions")
        self.assertEqual([httpx.Headers(c.kwargs["headers"])["Authorization"] for c in client.post.call_args_list],
                         ["Bearer key-a"] * 4 + ["Bearer key-b"])

    async def test_message_slots_rotate_only_on_dispatch(self):
        provider = make_provider(self.id())
        data = {"providers": [provider], "active_openai_providers": [{"provider_id": provider["id"], "key_index": 2}]}
        client = SimpleNamespace(post=AsyncMock(side_effect=lambda *a, **kw: success_response()))
        with patch("core.config_manager.load_config_data", return_value=data), \
             patch("core.forward.message.get_http_client", return_value=client):
            for _ in range(5):
                config_manager.get_active_openai_provider_configs()
                config_manager.get_active_message_timeout()
            configs = config_manager.get_active_openai_provider_configs()
            for _ in range(2):
                await _message_single_normal(make_request(), {}, "/v1/chat/completions", configs[0])
        self.assertEqual([httpx.Headers(c.kwargs["headers"])["Authorization"] for c in client.post.call_args_list],
                         ["Bearer key-a", "Bearer key-b"])

    async def test_single_image_provider_rotates(self):
        provider = make_provider(self.id())
        data = {"providers": [provider], "active_image_provider": provider["id"]}
        client = SimpleNamespace(post=AsyncMock(side_effect=lambda *a, **kw: httpx.Response(200, json={"data": []})))
        with patch("core.config_manager.load_config_data", return_value=data), \
             patch("core.forward.image.get_http_client", return_value=client), \
             patch("core.forward.image._backup_image_response", new=AsyncMock()):
            for _ in range(2):
                await forward_image_normal(make_request(), {}, "/v1/images/generations", getter=config_manager.get_active_image_base_url_and_key)
        self.assertEqual([httpx.Headers(c.kwargs["headers"])["Authorization"] for c in client.post.call_args_list],
                         ["Bearer key-a", "Bearer key-b"])

    async def test_image_form_rotates(self):
        provider = make_provider(self.id())
        data = {"providers": [provider], "active_image_provider": provider["id"]}
        client = SimpleNamespace(post=AsyncMock(side_effect=lambda *a, **kw: httpx.Response(200, json={"data": []})))
        with patch("core.config_manager.load_config_data", return_value=data), \
             patch("core.forward.image.get_http_client", return_value=client), \
             patch("core.forward.image._backup_image_response", new=AsyncMock()):
            for _ in range(2):
                request = make_request()
                request.headers = {"content-type": "multipart/form-data; boundary=test"}
                request.body = AsyncMock(return_value=b"--test--\r\n")
                await forward_image_form(request, "/v1/images/edits", getter=config_manager.get_active_image_base_url_and_key)
        self.assertEqual([httpx.Headers(c.kwargs["headers"])["Authorization"] for c in client.post.call_args_list],
                         ["Bearer key-a", "Bearer key-b"])

    async def test_stream_paths_and_stream_aggregation_config_rotate(self):
        for mode in ("base", "slot", "aggregate"):
            with self.subTest(mode=mode):
                provider = make_provider(f"{self.id()}-{mode}")
                response = httpx.Response(200)
                cm = SimpleNamespace(__aenter__=AsyncMock(return_value=response), __aexit__=AsyncMock())
                client = SimpleNamespace(stream=lambda *a, **kw: captured.append(httpx.Headers(kw["headers"])["Authorization"]) or cm)
                captured = []
                with patch("core.config_manager.get_active_provider", return_value=provider), \
                     patch("core.routes.proxy.get_active_provider", return_value=provider), \
                     patch("core.forward.base.get_http_client", return_value=client), \
                     patch("core.forward.message.get_http_client", return_value=client), \
                     patch("core.forward.base._prefetch_stream_until_output", new=AsyncMock(return_value=([], None, True))), \
                     patch("core.forward.message._prefetch_stream_until_output", new=AsyncMock(return_value=([], None, True))), \
                     patch("core.forward.base.stream_generator"):
                    for _ in range(2):
                        if mode == "base":
                            await forward_stream(make_request(), {}, "/v1/chat/completions")
                        else:
                            config = _active_provider_stream_config()[0] if mode == "aggregate" else {
                                "provider": provider, "provider_id": provider["id"], "base_url": provider["base_url"], "api_key": "key-c",
                            }
                            await _message_single_stream_open(make_request(), {}, "/v1/messages", config)
                self.assertEqual(captured, ["Bearer key-a", "Bearer key-b"])


class KeyRotationConfigTests(unittest.IsolatedAsyncioTestCase):
    async def test_config_rejects_non_boolean_rotation_setting(self):
        for value in ("false", 0, 1, None, [], {}):
            with self.subTest(value=value):
                request = SimpleNamespace(json=AsyncMock(return_value={"providers": [make_provider(key_rotation_enabled=value)]}))
                with patch("core.routes.admin.save_config_data") as save, \
                     patch("core.routes.admin.load_config_data", return_value={}), \
                     patch("core.routes.admin.proxy_manager.reset"):
                    with self.assertRaises(HTTPException) as raised:
                        await update_config(request)
                    self.assertEqual(raised.exception.status_code, 400)
                    save.assert_not_called()

    async def test_rotation_toggle_round_trips_through_config_api_and_sqlite(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with patch.multiple(storage, DATA_DIR=root, DATABASE_PATH=root / "config.db", CONFIG_JSON_PATH=root / "config.json", USAGE_JSON_PATH=root / "usage.json"), \
                 patch("core.routes.admin.proxy_manager.reset"):
                storage.initialize_storage()
                for enabled in (True, False):
                    data = {"providers": [make_provider(key_rotation_enabled=enabled)]}
                    request = SimpleNamespace(json=AsyncMock(return_value=data))
                    await update_config(request)
                    self.assertIs(storage.load_config()["providers"][0]["key_rotation_enabled"], enabled)


if __name__ == "__main__":
    unittest.main()
