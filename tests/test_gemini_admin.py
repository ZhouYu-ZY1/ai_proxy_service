import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from core import storage
from core.routes import admin


class GeminiAdminTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.enterContext(patch.multiple(storage, DATA_DIR=root, DATABASE_PATH=root / "test.db",
                                        CONFIG_JSON_PATH=root / "config.json", USAGE_JSON_PATH=root / "usage.json"))
        storage.initialize_storage()
        app = FastAPI()
        app.include_router(admin.router)
        app.dependency_overrides[admin.verify_admin_api] = lambda: None
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test.invalid", trust_env=False))
        self.outbound = []
        self.responses = {}
        upstream = httpx.AsyncClient

        def create_client(*args, **kwargs):
            return upstream(transport=httpx.MockTransport(self.respond), trust_env=False)

        self.enterContext(patch.object(admin.httpx, "AsyncClient", side_effect=create_client))

    def respond(self, request):
        self.outbound.append(request)
        response = self.responses.get((request.method, request.url.path, request.url.params.get("pageToken", "")))
        if isinstance(response, Exception):
            raise response
        if response is None:
            return httpx.Response(404, json={"error": {"message": "Unsupported protocol"}})
        status, body = response
        return httpx.Response(status, json=body)

    async def discover(self, base_url="https://upstream.invalid"):
        return await self.client.post("/api/provider-models/discover", json={"base_url": base_url, "api_key": "native-secret"})

    async def test_native_discovery_paginates_filters_normalizes_and_deduplicates(self):
        self.responses[("GET", "/v1beta/models", "")] = (200, {"models": [
            {"name": "models/gemini-flash", "supportedGenerationMethods": ["generateContent", "countTokens"]},
            {"name": "models/embedding", "supportedGenerationMethods": ["embedContent"]},
        ], "nextPageToken": "page two/+"})
        self.responses[("GET", "/v1beta/models", "page two/+")] = (200, {"models": [
            {"name": "models/gemini-pro", "supportedGenerationMethods": ["generateContent"]},
            {"name": "gemini-flash", "supportedGenerationMethods": ["generateContent"]},
        ]})
        response = await self.discover()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"openai_models": [], "anthropic_models": [], "gemini_models": ["gemini-flash", "gemini-pro"]})
        native = [request for request in self.outbound if request.url.path == "/v1beta/models"]
        self.assertEqual(len(native), 2)
        for request in native:
            self.assertEqual(request.headers.get("x-goog-api-key"), "native-secret")
            self.assertNotIn("authorization", request.headers)
            self.assertNotIn("key", request.url.params)

    async def test_openai_discovery_preserves_classification_with_native_unavailable(self):
        self.responses[("GET", "/v1/models", "")] = (200, {"data": [
            {"id": "gpt-test"}, {"id": "claude-test"}, {"id": "gemini-openai-compatible"}, "custom-model",
        ]})
        response = await self.discover()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {"openai_models": ["custom-model", "gemini-openai-compatible", "gpt-test"],
                                          "anthropic_models": ["claude-test"], "gemini_models": []})
        self.assertEqual(self.outbound[0].headers.get("authorization"), "Bearer native-secret")

    async def test_native_discovery_handles_versioned_base_without_duplicate_version(self):
        self.responses[("GET", "/gateway/v1beta/models", "")] = (200, {"models": [
            {"name": "models/gemini-pro", "supportedGenerationMethods": ["generateContent"]}]})
        response = await self.discover("https://upstream.invalid/gateway/v1beta")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["gemini_models"], ["gemini-pro"])

    async def test_native_timeout_does_not_hide_successful_compatible_discovery(self):
        self.responses[("GET", "/v1/models", "")] = (200, {"data": [{"id": "gpt-test"}]})
        self.responses[("GET", "/v1beta/models", "")] = httpx.ReadTimeout("native timeout")
        response = await self.discover()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["openai_models"], ["gpt-test"])
        self.assertEqual(response.json().get("gemini_models"), [])

    async def test_discovery_returns_upstream_error_when_all_protocols_fail(self):
        response = await self.discover()
        self.assertEqual(response.status_code, 502, response.text)
        self.assertIn("404", response.json()["detail"])

    async def test_native_probe_uses_generate_content_contents_and_google_header(self):
        self.responses[("POST", "/gateway/v1beta/models/gemini-pro:generateContent", "")] = (200, {"candidates": []})
        response = await self.client.post("/api/provider-models/test", json={
            "base_url": "https://upstream.invalid/gateway/v1beta", "api_key": "native-secret",
            "api_type": "gemini", "model": "models/gemini-pro", "endpoint": "/v1/chat/completions"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["ok"], response.text)
        self.assertEqual(len(self.outbound), 1)
        sent = self.outbound[0]
        payload = json.loads(sent.content)
        self.assertEqual(payload["contents"], [{"role": "user", "parts": [{"text": "hi"}]}])
        self.assertNotIn("model", payload)
        self.assertNotIn("messages", payload)
        self.assertEqual(sent.headers["x-goog-api-key"], "native-secret")
        self.assertNotIn("authorization", sent.headers)

    async def test_native_probe_surfaces_upstream_error(self):
        self.responses[("POST", "/v1beta/models/gemini-pro:generateContent", "")] = (429, {"error": {"message": "Quota exhausted"}})
        response = await self.client.post("/api/provider-models/test", json={
            "base_url": "https://upstream.invalid", "api_key": "native-secret", "api_type": "gemini", "model": "gemini-pro"})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()["ok"])
        self.assertIn("Quota exhausted", response.json()["message"])

    async def test_gemini_model_map_round_trip_reset_and_slots_remain_independent(self):
        response = await self.client.post("/api/config", json={
            "providers": [{"id": "native", "name": "Native", "base_url": "https://upstream.invalid", "keys": ["secret"]}],
            "active_provider": "native", "active_gemini_providers": [{"provider_id": "native", "key_index": 0}],
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["active_gemini_providers"][0]["provider_id"], "native")
        default = (await self.client.get("/api/model-map?provider=native")).json()
        self.assertIn("gemini", default)
        await self.client.post("/api/model-map", json=default)
        mapping = {**default, "gemini": {"low": "gemini-flash", "medium": "gemini-middle", "high": "gemini-pro",
                                        "other": {"mode": "override", "model": "gemini-custom"}}}
        saved = await self.client.post("/api/model-map?provider=native", json=mapping)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["gemini"], mapping["gemini"])
        self.assertEqual((await self.client.get("/api/model-map?provider=native")).json(), saved.json())
        reset = await self.client.post("/api/model-map/reset?provider=native")
        self.assertEqual(reset.json(), default)
        await self.client.post("/api/model-map", json=mapping)
        global_reset = await self.client.post("/api/model-map/reset")
        self.assertEqual(global_reset.json()["gemini"], default["gemini"])


if __name__ == "__main__":
    unittest.main()
