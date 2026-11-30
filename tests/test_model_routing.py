import json
import unittest
from unittest.mock import AsyncMock, patch

from core.config_manager import (
    get_active_openai_provider_configs,
    get_active_provider,
    get_provider_by_id,
    get_provider_model_map,
    normalize_model_map,
    sanitize_archived_provider_references,
    validate_model_map,
)
from core.model import prepare_anthropic_body, prepare_openai_body
from core.routes.admin import discover_provider_models


def _model_map(openai_other=None, anthropic_other=None):
    return {
        "openai": {
            "low": "openai-low-target",
            "medium": "openai-medium-target",
            "high": "openai-high-target",
            "other": openai_other or {"mode": "passthrough", "model": ""},
        },
        "anthropic": {
            "low": "anthropic-low-target",
            "medium": "anthropic-medium-target",
            "high": "anthropic-high-target",
            "other": anthropic_other or {"mode": "passthrough", "model": ""},
        },
    }


class ModelRoutingTests(unittest.TestCase):
    @patch("core.model.get_provider_model_map")
    def test_openai_tier_mapping_takes_priority_over_other_rule(self, get_map):
        get_map.return_value = _model_map(
            openai_other={"mode": "override", "model": "fallback-target"}
        )

        payload, target = prepare_openai_body(
            {"model": "openai-high", "messages": []}, provider={"id": "provider-a"}
        )

        self.assertEqual("openai-high-target", target)
        self.assertEqual("openai-high-target", payload["model"])

    @patch("core.model.get_provider_model_map")
    def test_openai_other_model_can_be_overridden(self, get_map):
        get_map.return_value = _model_map(
            openai_other={"mode": "override", "model": "fallback-target"}
        )

        payload, target = prepare_openai_body(
            {"model": "gpt-client-model", "messages": []}, provider={"id": "provider-a"}
        )

        self.assertEqual("fallback-target", target)
        self.assertEqual("fallback-target", payload["model"])

    @patch("core.model.get_provider_model_map")
    def test_anthropic_other_model_is_preserved_in_passthrough_mode(self, get_map):
        get_map.return_value = _model_map()

        payload, target = prepare_anthropic_body(
            {"model": "claude-client-model", "messages": []}, provider={"id": "provider-a"}
        )

        self.assertEqual("claude-client-model", target)
        self.assertEqual("claude-client-model", payload["model"])

    @patch("core.model.get_provider_model_map")
    def test_anthropic_other_model_can_be_overridden(self, get_map):
        get_map.return_value = _model_map(
            anthropic_other={"mode": "override", "model": "claude-fallback"}
        )

        payload, target = prepare_anthropic_body(
            {"model": "claude-client-model", "messages": []}, provider={"id": "provider-a"}
        )

        self.assertEqual("claude-fallback", target)
        self.assertEqual("claude-fallback", payload["model"])

    @patch("core.model.get_provider_model_map")
    def test_slot_override_keeps_highest_priority(self, get_map):
        get_map.return_value = _model_map(
            openai_other={"mode": "override", "model": "fallback-target"}
        )

        _, target = prepare_openai_body(
            {"model": "openai-high", "messages": []},
            provider={"id": "provider-a"},
            override_model="slot-target",
        )

        self.assertEqual("slot-target", target)

    @patch("core.model.get_provider_model_map")
    def test_each_provider_uses_its_own_other_model(self, get_map):
        maps = {
            "provider-a": _model_map(
                openai_other={"mode": "override", "model": "target-a"}
            ),
            "provider-b": _model_map(
                openai_other={"mode": "override", "model": "target-b"}
            ),
        }
        get_map.side_effect = maps.__getitem__

        _, target_a = prepare_openai_body(
            {"model": "client-model"}, provider={"id": "provider-a"}
        )
        _, target_b = prepare_openai_body(
            {"model": "client-model"}, provider={"id": "provider-b"}
        )

        self.assertEqual("target-a", target_a)
        self.assertEqual("target-b", target_b)


class ModelMapValidationTests(unittest.TestCase):
    def test_old_model_map_defaults_to_passthrough(self):
        normalized = normalize_model_map({
            "openai": {"low": "low", "medium": "medium", "high": "high"},
            "anthropic": {"low": "low", "medium": "medium", "high": "high"},
        })

        self.assertEqual(
            {"mode": "passthrough", "model": ""}, normalized["openai"]["other"]
        )
        self.assertEqual(
            {"mode": "passthrough", "model": ""}, normalized["anthropic"]["other"]
        )

    def test_corrupted_override_safely_falls_back_to_passthrough(self):
        normalized = normalize_model_map({
            "openai": {"other": {"mode": "override", "model": "  "}},
        })

        self.assertEqual("passthrough", normalized["openai"]["other"]["mode"])

    def test_override_requires_target_model(self):
        with self.assertRaisesRegex(ValueError, "必须填写目标模型"):
            validate_model_map({
                "openai": {"other": {"mode": "override", "model": "  "}},
                "anthropic": {"other": {"mode": "passthrough", "model": ""}},
            })

    def test_unknown_other_mode_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "处理方式无效"):
            validate_model_map({
                "openai": {"other": {"mode": "unknown", "model": "target"}},
                "anthropic": {"other": {"mode": "passthrough", "model": ""}},
            })


class ArchivedProviderTests(unittest.TestCase):
    def test_archived_provider_is_hidden_from_normal_lookup(self):
        data = {
            "providers": [
                {"id": "archived", "archived": True},
                {"id": "live"},
            ]
        }

        self.assertIsNone(get_provider_by_id("archived", data))
        self.assertEqual(
            "archived",
            get_provider_by_id("archived", data, include_archived=True)["id"],
        )
        self.assertEqual("live", get_provider_by_id("live", data)["id"])

    @patch("core.config_manager.load_config_data")
    def test_archived_provider_model_map_remains_manageable(self, load_config):
        archived_map = _model_map()
        load_config.return_value = {
            "providers": [
                {"id": "archived", "archived": True, "model_map": archived_map},
            ]
        }

        self.assertEqual(
            "openai-high-target",
            get_provider_model_map("archived")["openai"]["high"],
        )

    def test_archiving_removes_every_active_reference(self):
        data = {
            "providers": [
                {"id": "archived", "archived": True},
                {"id": "live"},
            ],
            "active_provider": "archived",
            "active_image_provider": "archived",
            "active_openai_providers": [
                {"provider_id": "archived"},
                {"provider_id": "live"},
            ],
            "active_anthropic_providers": [{"provider_id": "archived"}],
            "active_image_providers": [{"provider_id": "archived"}],
            "active_message_providers": [{"provider_id": "archived"}],
        }

        sanitize_archived_provider_references(data)

        self.assertEqual("", data["active_provider"])
        self.assertEqual("", data["active_image_provider"])
        self.assertEqual([{"provider_id": "live"}], data["active_openai_providers"])
        self.assertEqual([], data["active_anthropic_providers"])
        self.assertEqual([], data["active_image_providers"])
        self.assertEqual([], data["active_message_providers"])

    @patch("core.config_manager.load_config_data")
    def test_archived_provider_cannot_become_runtime_slot(self, load_config):
        load_config.return_value = {
            "providers": [
                {
                    "id": "archived",
                    "archived": True,
                    "base_url": "https://archived.example",
                    "keys": [{"key": "sk-archived"}],
                },
                {
                    "id": "live",
                    "base_url": "https://live.example",
                    "keys": [{"key": "sk-live"}],
                },
            ],
            "active_provider": "archived",
            "active_openai_providers": [
                {"provider_id": "archived", "key_index": 0},
                {"provider_id": "live", "key_index": 0},
            ],
        }

        self.assertIsNone(get_active_provider())
        configs = get_active_openai_provider_configs()
        self.assertEqual(["live"], [item["provider_id"] for item in configs])


class _JsonRequest:
    def __init__(self, body):
        self.body = body

    async def json(self):
        return self.body


class DraftProviderModelTests(unittest.IsolatedAsyncioTestCase):
    @patch("core.routes.admin.save_config_data")
    @patch("core.routes.admin.get_provider_by_id")
    @patch("core.routes.admin._fetch_provider_models", new_callable=AsyncMock)
    async def test_model_discovery_uses_draft_credentials_without_persisting(
        self,
        fetch_models,
        get_provider,
        save_config,
    ):
        fetch_models.return_value = {
            "openai_models": ["gpt-test"],
            "anthropic_models": ["claude-test"],
        }

        response = await discover_provider_models(_JsonRequest({
            "base_url": " https://draft.example/ ",
            "api_key": " sk-draft ",
        }))

        self.assertEqual(200, response.status_code)
        self.assertEqual(
            ["gpt-test"],
            json.loads(response.body)["openai_models"],
        )
        fetch_models.assert_awaited_once_with(
            "https://draft.example", "sk-draft", "未保存服务商"
        )
        get_provider.assert_not_called()
        save_config.assert_not_called()


if __name__ == "__main__":
    unittest.main()
