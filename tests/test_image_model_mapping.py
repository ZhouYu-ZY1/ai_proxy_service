import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import HTTPException

from core.forward import image
from core.forward.multipart import _extract_multipart_field
from core.key_rotation import ProviderKeyRotation
from core.routes import proxy


CLIENT_MODEL = "client-image-model"
BOUNDARY = "image-mapping-test"
IMAGE_BYTES = b"\x89PNG\r\n\x00image-bytes\xff"


def config(slot, model):
    provider = {
        "id": f"image-provider-{slot}",
        "keys": [f"key-{slot}-a", f"key-{slot}-b"],
        "key_rotation_enabled": True,
    }
    return {
        "slot": slot, "model": model, "provider": provider,
        "base_url": f"https://slot-{slot}.example", "api_key": "unused-key",
    }


def multipart_body(model=CLIENT_MODEL):
    fields = {"task_id": "image-task", "prompt": "draw a tree"}
    if model is not None:
        fields["model"] = model
    body = b"".join(
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    )
    return body + (
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="image"; filename="input.png"\r\n'
        'Content-Type: image/png\r\n\r\n'
    ).encode() + IMAGE_BYTES + f"\r\n--{BOUNDARY}--\r\n".encode()


def request(model=CLIENT_MODEL):
    payload = {"model": model, "task_id": "image-task", "prompt": "draw a tree"}
    return SimpleNamespace(
        headers={"content-type": f"multipart/form-data; boundary={BOUNDARY}"},
        state=SimpleNamespace(audit_model=model),
        body=AsyncMock(return_value=multipart_body(model)),
        json=AsyncMock(return_value=payload),
    )


class ImageModelMappingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.configs = self.enterContext(patch.object(image, "get_active_image_provider_configs", return_value=[]))
        self.client = SimpleNamespace(post=AsyncMock(return_value=httpx.Response(200, json={"data": []})))
        self.enterContext(patch.object(image, "get_http_client", return_value=self.client))
        self.backup = self.enterContext(patch.object(image, "_backup_image_response", new_callable=AsyncMock))
        self.enterContext(patch.object(image, "provider_key_rotation", ProviderKeyRotation()))
        self.enterContext(patch.object(image, "image_semaphore", asyncio.Semaphore(2)))
        self.enterContext(patch.object(image, "_image_tasks", {}))
        self.enterContext(patch.object(image, "_image_task_lock", asyncio.Lock()))
        self.getter = Mock(return_value=("https://legacy.example", "legacy-key"))

    async def forward(self, req, form=False):
        if form:
            return await image.forward_image_form(req, "/v1/images/edits", getter=self.getter)
        return await image.forward_image_normal(
            req, await req.json(), "/v1/images/generations", getter=self.getter,
        )

    def sent_models(self, form=False):
        bodies = [call.kwargs["content"] for call in self.client.post.call_args_list]
        return [(_extract_multipart_field(body, "model") if form else json.loads(body).get("model")) for body in bodies]

    async def assert_single_mapping(self, form=False, client_model=CLIENT_MODEL):
        self.configs.return_value = [config(2, "mapped-single")]
        req = request(client_model)
        result = await self.forward(req, form)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.sent_models(form), ["mapped-single"])
        self.assertEqual(req.state.audit_model, "mapped-single")
        self.assertEqual(self.backup.await_args.args[1]["model"], "mapped-single")
        self.assertTrue(self.client.post.call_args.args[0].startswith("https://slot-2.example/"))
        self.assertEqual(httpx.Headers(self.client.post.call_args.kwargs["headers"])["Authorization"], "Bearer key-2-a")
        self.getter.assert_not_called()
        if form:
            self.assertIn(IMAGE_BYTES, self.client.post.call_args.kwargs["content"])
            self.assertEqual(_extract_multipart_field(self.client.post.call_args.kwargs["content"], "prompt"), "draw a tree")
        else:
            self.assertEqual((await req.json())["model"], client_model)

    async def test_single_json_uses_mapped_model_and_slot_credentials(self):
        await self.assert_single_mapping()

    async def test_single_multipart_uses_mapped_model_without_changing_image(self):
        await self.assert_single_mapping(form=True)

    async def test_single_multipart_inserts_missing_mapped_model(self):
        await self.assert_single_mapping(form=True, client_model=None)

    async def test_unmapped_slot_preserves_client_model(self):
        for form in (False, True):
            with self.subTest(form=form):
                self.configs.return_value = [config(1, "")]
                self.client.post.reset_mock()
                req = request()
                await self.forward(req, form)
                self.assertEqual(self.sent_models(form), [CLIENT_MODEL])
                self.assertEqual(req.state.audit_model, CLIENT_MODEL)
                if form:
                    self.assertEqual(self.client.post.call_args.kwargs["content"], multipart_body())

    async def test_no_slot_preserves_legacy_getter_and_client_model(self):
        for form in (False, True):
            with self.subTest(form=form):
                self.client.post.reset_mock()
                self.getter.reset_mock()
                req = request()
                await self.forward(req, form)
                self.assertEqual(self.sent_models(form), [CLIENT_MODEL])
                self.assertEqual(req.state.audit_model, CLIENT_MODEL)
                self.getter.assert_called_once_with()
                self.assertEqual(httpx.Headers(self.client.post.call_args.kwargs["headers"])["Authorization"], "Bearer legacy-key")

    async def assert_dispatch_log(self, form=False):
        self.configs.return_value = [config(1, "mapped-log")]
        with self.assertLogs("ai_proxy_service", level="INFO") as logs:
            await self.forward(request(), form)
        dispatch_logs = [record.getMessage() for record in logs.records if record.getMessage().startswith("转发图像")]
        self.assertTrue(any("mapped-log" in line for line in dispatch_logs))
        self.assertFalse(any(CLIENT_MODEL in line for line in dispatch_logs))

    async def test_json_logs_actual_dispatched_model(self):
        await self.assert_dispatch_log()

    async def test_multipart_logs_actual_dispatched_model(self):
        await self.assert_dispatch_log(form=True)

    async def assert_first_slot_winner(self, form=False):
        self.configs.return_value = [config(1, "mapped-primary"), config(2, "mapped-backup")]
        req = request()
        await self.forward(req, form)
        self.assertEqual(self.sent_models(form), ["mapped-primary"])
        self.assertEqual(req.state.audit_model, "mapped-primary")
        self.assertEqual(req.state.provider_api_keys, {"image-provider-1": "key-1-a"})

    async def test_dual_json_first_success_audits_primary_without_rotating_backup(self):
        await self.assert_first_slot_winner()

    async def test_dual_multipart_first_success_audits_primary_without_rotating_backup(self):
        await self.assert_first_slot_winner(form=True)

    async def assert_fallback(self, form=False):
        self.configs.return_value = [config(1, "mapped-primary"), config(2, "mapped-backup")]
        req = request()
        audited_at_dispatch = []

        async def post(*args, **kwargs):
            audited_at_dispatch.append(req.state.audit_model)
            return httpx.Response(503 if len(audited_at_dispatch) == 1 else 200, json={"data": []})

        self.client.post.side_effect = post
        response = await self.forward(req, form)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.sent_models(form), ["mapped-primary", "mapped-backup"])
        self.assertEqual(req.state.audit_model, "mapped-backup")
        self.assertEqual(audited_at_dispatch, ["mapped-primary", "mapped-backup"])
        self.assertEqual([call.args[1]["model"] for call in self.backup.await_args_list], ["mapped-primary", "mapped-backup"])

    async def test_json_fallback_audits_actual_winner(self):
        await self.assert_fallback()

    async def test_multipart_fallback_audits_actual_winner(self):
        await self.assert_fallback(form=True)

    async def test_timeout_fallback_audits_backup_for_json_and_multipart(self):
        for form in (False, True):
            with self.subTest(form=form):
                image._image_tasks.clear()
                self.configs.return_value = [config(1, "mapped-primary"), config(2, "mapped-backup")]
                self.client.post.side_effect = [httpx.ReadTimeout("test timeout"), httpx.Response(200, json={"data": []})]
                req = request()
                await self.forward(req, form)
                self.assertEqual(req.state.audit_model, "mapped-backup")

    async def test_unmapped_backup_uses_client_model_not_primary_mapping(self):
        for form in (False, True):
            with self.subTest(form=form):
                image._image_tasks.clear()
                self.client.post.reset_mock()
                self.configs.return_value = [config(1, "mapped-primary"), config(2, "")]
                self.client.post.side_effect = [httpx.Response(503), httpx.Response(200, json={"data": []})]
                req = request()
                await self.forward(req, form)
                self.assertEqual(self.sent_models(form), ["mapped-primary", CLIENT_MODEL])
                self.assertEqual(req.state.audit_model, CLIENT_MODEL)

    async def test_all_failed_branches_audit_final_model(self):
        for form in (False, True):
            for final in (httpx.Response(429, text="busy"), httpx.ConnectError("offline")):
                with self.subTest(form=form, final=type(final).__name__):
                    image._image_tasks.clear()
                    self.configs.return_value = [config(1, "mapped-primary"), config(2, "mapped-final")]
                    self.client.post.side_effect = [httpx.Response(503), final]
                    req = request()
                    with self.assertRaises(HTTPException) as raised:
                        await self.forward(req, form)
                    self.assertEqual(raised.exception.status_code, 429 if isinstance(final, httpx.Response) else 502)
                    self.assertEqual(req.state.audit_model, "mapped-final")

    async def test_completed_duplicate_copies_original_model_and_tuple_contract(self):
        self.configs.return_value = [config(1, "mapped-primary"), config(2, "mapped-winner")]
        self.client.post.side_effect = [httpx.Response(503), httpx.Response(200, json={"data": []})]
        original = request()
        result = await self.forward(original)
        state = await image.get_existing_image_task("image-task")
        self.assertEqual(await state.future, (result.status_code, result.body, result.media_type))
        self.configs.return_value = [config(1, "changed-primary"), config(2, "changed-backup")]
        follower = request("different-client-model")
        duplicate = await self.forward(follower)
        self.assertEqual(duplicate.body, result.body)
        self.assertEqual(follower.state.audit_model, "mapped-winner")
        self.assertEqual(self.client.post.await_count, 2)
        self.assertFalse(hasattr(follower.state, "provider_api_keys"))

    async def test_inflight_duplicate_copies_winner_model(self):
        self.configs.return_value = [config(1, "mapped-primary"), config(2, "mapped-winner")]
        dispatched, release = asyncio.Event(), asyncio.Event()
        calls = 0

        async def post(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                dispatched.set()
                await release.wait()
                return httpx.Response(503)
            return httpx.Response(200, json={"data": []})

        self.client.post.side_effect = post
        original = asyncio.create_task(self.forward(request()))
        follower_request = request("different-client-model")
        try:
            await asyncio.wait_for(dispatched.wait(), timeout=1)
            follower = asyncio.create_task(self.forward(follower_request))
            await asyncio.sleep(0)
            release.set()
            result, duplicate = await asyncio.wait_for(asyncio.gather(original, follower), timeout=1)
        finally:
            release.set()
            await original
        self.assertEqual(result.body, duplicate.body)
        self.assertEqual(follower_request.state.audit_model, "mapped-winner")
        self.assertEqual(self.client.post.await_count, 2)

    async def test_failed_duplicate_copies_final_model(self):
        self.configs.return_value = [config(1, "mapped-primary"), config(2, "mapped-final")]
        self.client.post.side_effect = [httpx.Response(503), httpx.Response(429)]
        with self.assertRaises(HTTPException):
            await self.forward(request())
        follower = request("different-client-model")
        with self.assertRaises(HTTPException) as raised:
            await self.forward(follower)
        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(follower.state.audit_model, "mapped-final")
        self.assertEqual(self.client.post.await_count, 2)

    async def test_single_mapped_slot_rotates_once_per_new_request(self):
        self.configs.return_value = [config(1, "mapped-single")]
        for _ in range(3):
            await self.forward(request())
        self.assertEqual(self.sent_models(), ["mapped-single"] * 3)
        self.assertEqual(
            [httpx.Headers(call.kwargs["headers"])["Authorization"] for call in self.client.post.call_args_list],
            ["Bearer key-1-a", "Bearer key-1-b", "Bearer key-1-a"],
        )

    async def test_routes_persist_actual_models_and_statistics(self):
        from app import app
        from core import storage

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            with patch.multiple(
                storage, DATA_DIR=root, DATABASE_PATH=root / "audit.db",
                CONFIG_JSON_PATH=root / "config.json", USAGE_JSON_PATH=root / "usage.json",
            ), patch.object(proxy, "verify_general_auth"):
                # ASGITransport does not run lifespan or open a listening socket.
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    for form in (False, True):
                        for fallback in (False, True):
                            with self.subTest(form=form, fallback=fallback):
                                image._image_tasks.clear()
                                model = f"mapped-{'form' if form else 'json'}-{'backup' if fallback else 'single'}"
                                self.configs.return_value = (
                                    [config(1, "mapped-failed-primary"), config(2, model)]
                                    if fallback else [config(1, model)]
                                )
                                self.client.post.side_effect = (
                                    [httpx.Response(503), httpx.Response(200, json={"data": []})]
                                    if fallback else [httpx.Response(200, json={"data": []})]
                                )
                                if form:
                                    response = await client.post(
                                        "/v1/images/edits", content=multipart_body(),
                                        headers={"content-type": f"multipart/form-data; boundary={BOUNDARY}"},
                                    )
                                else:
                                    response = await client.post("/v1/images/generations", json=await request().json())
                                self.assertEqual(response.status_code, 200)
                                statistics = storage.load_usage_stability(None, None, model=model)
                                self.assertEqual(statistics["summary"]["total"], 1)
                                self.assertEqual(statistics["summary"]["success"], 1)
                                self.assertEqual(statistics["requests"][0]["model"], model)
                                self.assertEqual(statistics["models"][0]["model"], model)
                    self.assertEqual(storage.load_usage_stability(None, None)["summary"]["total"], 4)
                    self.assertEqual(storage.load_usage_stability(None, None, model=CLIENT_MODEL)["summary"]["total"], 0)

    async def test_generation_route_leaves_model_resolution_to_forwarder(self):
        req = request()
        del req.state.audit_model

        async def forward(req, *args, **kwargs):
            self.assertFalse(hasattr(req.state, "audit_model"))
            req.state.audit_model = "mapped-route"
            return httpx.Response(200)

        with patch.object(proxy, "verify_general_auth"), \
             patch.object(proxy, "forward_image_normal", new=AsyncMock(side_effect=forward)), \
             self.assertLogs("ai_proxy_service", level="INFO") as logs:
            await proxy.image_generations(req, authorization="test")
        self.assertEqual(req.state.audit_model, "mapped-route")
        self.assertFalse(any(CLIENT_MODEL in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()
