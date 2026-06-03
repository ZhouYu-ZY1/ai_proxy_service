import asyncio
import unittest
import uuid
from unittest.mock import patch

from utils.config_manager import get_active_image_provider_configs
from utils.forward import (
    _ensure_task_id,
    _forward_dual_image_form,
    _forward_dual_image_normal,
    _multipart_with_overrides,
    get_or_create_image_task,
)


class DualImageGenerationTests(unittest.TestCase):
    def test_active_image_provider_configs_prefers_dual_entries(self):
        data = {
            "active_image_provider": "legacy",
            "active_image_providers": [
                {"provider_id": "first", "key_index": 1, "model": "model-a"},
                {"provider_id": "second", "key_index": 0, "model": "model-b"},
            ],
            "providers": [
                {
                    "id": "first",
                    "base_url": "https://first.example/",
                    "keys": [{"key": "first-key-0"}, {"key": "first-key-1"}],
                },
                {
                    "id": "second",
                    "base_url": "https://second.example/",
                    "keys": ["second-key-0"],
                },
                {
                    "id": "legacy",
                    "base_url": "https://legacy.example/",
                    "keys": ["legacy-key-0"],
                },
            ],
        }
        with patch("utils.config_manager.load_config_data", return_value=data):
            configs = get_active_image_provider_configs()

        self.assertEqual(
            configs,
            [
                {
                    "provider_id": "first",
                    "base_url": "https://first.example/",
                    "api_key": "first-key-1",
                    "model": "model-a",
                    "slot": 1,
                },
                {
                    "provider_id": "second",
                    "base_url": "https://second.example/",
                    "api_key": "second-key-0",
                    "model": "model-b",
                    "slot": 2,
                },
            ],
        )

    def test_active_image_provider_configs_falls_back_to_legacy(self):
        data = {
            "active_image_provider": "legacy",
            "providers": [
                {
                    "id": "legacy",
                    "base_url": "https://legacy.example/",
                    "keys": [{"key": "legacy-key-0"}],
                    "active_key_index": 0,
                }
            ],
        }
        with patch("utils.config_manager.load_config_data", return_value=data):
            configs = get_active_image_provider_configs()

        self.assertEqual(
            configs,
            [
                {
                    "provider_id": "legacy",
                    "base_url": "https://legacy.example/",
                    "api_key": "legacy-key-0",
                    "model": "",
                    "slot": 1,
                }
            ],
        )

    def test_get_or_create_image_task_reuses_running_task_for_same_id(self):
        async def run():
            first_task, first_created = await get_or_create_image_task("task-a")
            second_task, second_created = await get_or_create_image_task("task-a")

            self.assertTrue(first_created)
            self.assertFalse(second_created)
            self.assertIs(first_task, second_task)
            self.assertFalse(first_task.future.done())
            first_task.future.set_result((200, b"{}", "application/json"))
            self.assertEqual(await second_task.future, (200, b"{}", "application/json"))

        asyncio.run(run())
    def test_multipart_with_overrides_replaces_model_and_adds_task_id(self):
        body = (
            b"--abc\r\n"
            b"Content-Disposition: form-data; name=\"model\"\r\n\r\n"
            b"gpt-image-2\r\n"
            b"--abc\r\n"
            b"Content-Disposition: form-data; name=\"prompt\"\r\n\r\n"
            b"hello\r\n"
            b"--abc--\r\n"
        )

        result = _multipart_with_overrides(body, "abc", {"model": "slot-model", "task_id": "task_2"})

        self.assertIn(b"slot-model", result)
        self.assertNotIn(b"gpt-image-2", result)
        self.assertIn(b'name="task_id"', result)
        self.assertIn(b"task_2", result)
        self.assertIn(b"hello", result)
    def test_missing_task_id_is_generated_as_uuid(self):
        payload = {"model": "gpt-image-2"}

        task_id = _ensure_task_id(payload)

        self.assertEqual(payload["task_id"], task_id)
        self.assertEqual(str(uuid.UUID(task_id)), task_id)

    def test_existing_task_id_is_reused(self):
        payload = {"model": "gpt-image-2", "task_id": "existing-task"}

        task_id = _ensure_task_id(payload)

        self.assertEqual(task_id, "existing-task")
        self.assertEqual(payload["task_id"], "existing-task")

    def test_dual_image_generation_uses_second_provider_only_after_first_fails(self):
        async def run():
            calls = []
            configs = [
                {"base_url": "https://first.example", "api_key": "first-key", "model": "model-a", "slot": 1},
                {"base_url": "https://second.example", "api_key": "second-key", "model": "model-b", "slot": 2},
            ]

            class FakeResponse:
                def __init__(self, status_code, content):
                    self.status_code = status_code
                    self.content = content
                    self.headers = {"content-type": "application/json"}
                    self.text = content.decode()

            async def fake_run_branch(request, payload, path, config):
                calls.append(config["slot"])
                if config["slot"] == 1:
                    return FakeResponse(500, b'{"error":"first failed"}')
                return FakeResponse(200, b'{"data":[]}')

            with patch("utils.forward._run_image_generation_branch", side_effect=fake_run_branch):
                response = await _forward_dual_image_normal(None, {"model": "original", "task_id": "task-seq"}, "/v1/images/generations", configs)

            self.assertEqual(calls, [1, 2])
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.body, b'{"data":[]}')

        asyncio.run(run())

    def test_dual_image_generation_does_not_call_second_provider_when_first_succeeds(self):
        async def run():
            calls = []
            configs = [
                {"base_url": "https://first.example", "api_key": "first-key", "model": "model-a", "slot": 1},
                {"base_url": "https://second.example", "api_key": "second-key", "model": "model-b", "slot": 2},
            ]

            class FakeResponse:
                status_code = 200
                content = b'{"data":[]}'
                headers = {"content-type": "application/json"}
                text = '{"data":[]}'

            async def fake_run_branch(request, payload, path, config):
                calls.append(config["slot"])
                return FakeResponse()

            with patch("utils.forward._run_image_generation_branch", side_effect=fake_run_branch):
                response = await _forward_dual_image_normal(None, {"model": "original", "task_id": "task-first"}, "/v1/images/generations", configs)

            self.assertEqual(calls, [1])
            self.assertEqual(response.status_code, 200)

        asyncio.run(run())

    def test_dual_image_form_uses_second_provider_only_after_first_fails(self):
        async def run():
            calls = []
            body = (
                b"--abc\r\n"
                b"Content-Disposition: form-data; name=\"model\"\r\n\r\n"
                b"gpt-image-2\r\n"
                b"--abc\r\n"
                b"Content-Disposition: form-data; name=\"prompt\"\r\n\r\n"
                b"hello\r\n"
                b"--abc--\r\n"
            )
            configs = [
                {"base_url": "https://first.example", "api_key": "first-key", "model": "model-a", "slot": 1},
                {"base_url": "https://second.example", "api_key": "second-key", "model": "model-b", "slot": 2},
            ]

            class FakeResponse:
                def __init__(self, status_code, content):
                    self.status_code = status_code
                    self.content = content
                    self.headers = {"content-type": "application/json"}
                    self.text = content.decode()

            async def fake_post_form(branch_body, content_type, payload, path, config):
                calls.append(config["slot"])
                if config["slot"] == 1:
                    return FakeResponse(500, b'{"error":"first failed"}')
                return FakeResponse(200, b'{"data":[]}')

            with patch("utils.forward._post_image_form", side_effect=fake_post_form):
                response = await _forward_dual_image_form(
                    body,
                    "multipart/form-data; boundary=abc",
                    {"model": "original", "task_id": "task-edit"},
                    "/v1/images/edits",
                    configs,
                )

            self.assertEqual(calls, [1, 2])
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.body, b'{"data":[]}')

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
