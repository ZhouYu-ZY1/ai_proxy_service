import copy
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

from core import config_manager
from core.key_rotation import ProviderKeyRotation


def request():
    return SimpleNamespace(state=SimpleNamespace())


class ProviderKeyRotationTests(unittest.TestCase):
    def setUp(self):
        self.rotation = ProviderKeyRotation()
        self.provider = {
            "id": "one", "keys": ["a", {"key": "b", "remark": "second"}, "c"],
            "key_rotation_enabled": True,
        }

    def select(self, provider=None, fallback="manual"):
        return self.rotation.select(request(), provider or self.provider, fallback)

    def test_disabled_or_missing_setting_keeps_manual_key(self):
        for settings in ({"key_rotation_enabled": False}, {}):
            provider = {"id": "one", "keys": ["a", "b"], **settings}
            self.assertEqual([self.select(provider) for _ in range(4)], ["manual"] * 4)

    def test_pinned_key_bypasses_request_cache_and_does_not_advance_rotation(self):
        current = request()
        self.assertEqual(self.rotation.select(current, self.provider, 'manual'), 'a')
        self.assertEqual(self.rotation.select(current, self.provider, 'c', pinned=True), 'c')
        self.assertEqual(self.rotation.select(current, self.provider, 'b', pinned=True), 'b')
        self.assertEqual(self.rotation.select(current, self.provider, 'manual'), 'a')
        self.assertEqual(self.select(), 'b')

    def test_only_one_key_does_not_need_valid_selected_index(self):
        self.provider["keys"] = [{"key": "only"}]
        self.assertEqual([self.select(fallback="") for _ in range(4)], ["only"] * 4)

    def test_empty_and_unusable_keys_are_skipped(self):
        self.provider["keys"] = ["", None, {}, {"key": ""}, "  ", "a", {"key": "b"}]
        self.assertEqual([self.select() for _ in range(4)], ["a", "b", "a", "b"])
        self.provider["keys"] = []
        self.assertEqual(self.select(), "")

    def test_providers_have_independent_cursors(self):
        second = {**self.provider, "id": "two"}
        self.assertEqual(self.select(), "a")
        self.assertEqual(self.select(), "b")
        self.assertEqual(self.select(second), "a")
        self.assertEqual(self.select(), "c")
        self.assertEqual(self.select(second), "b")

    def test_same_request_keeps_selected_key_across_slots_and_key_edits(self):
        incoming = request()
        self.assertEqual(self.rotation.select(incoming, self.provider, "manual-one"), "a")
        self.provider["keys"] = ["new-a", "new-b"]
        self.assertEqual(self.rotation.select(incoming, self.provider, "manual-two"), "a")
        self.assertEqual(self.select(), "new-a")

    def test_key_changes_reset_but_remark_changes_preserve_position(self):
        self.assertEqual(self.select(), "a")
        self.provider["keys"][1]["remark"] = "updated"
        self.rotation.sync([self.provider])
        self.assertEqual(self.select(), "b")
        self.provider["keys"] = ["c", "b"]
        self.assertEqual(self.select(), "c")
        self.assertEqual(self.select(), "b")

    def test_turning_off_then_on_restarts_even_without_intervening_request(self):
        self.assertEqual(self.select(), "a")
        self.rotation.sync([{**self.provider, "key_rotation_enabled": False}])
        self.rotation.sync([self.provider])
        self.assertEqual(self.select(), "a")

    def test_archiving_or_deleting_provider_discards_cursor(self):
        for providers in ([], [{**self.provider, "archived": True}]):
            self.assertEqual(self.select(), "a")
            self.rotation.sync(providers)
        self.assertEqual(self.select(), "a")

    def test_configuration_read_does_not_consume_key(self):
        with patch("core.config_manager.get_active_provider", return_value={**self.provider, "base_url": "https://test.example"}), \
             patch("core.config_manager.provider_key_rotation", self.rotation):
            for _ in range(5):
                self.assertEqual(config_manager.get_active_base_url_and_key(), ("https://test.example", "a"))
        self.assertEqual(self.select(), "a")

    def test_concurrent_requests_distribute_keys_evenly(self):
        with ThreadPoolExecutor(max_workers=12) as pool:
            keys = list(pool.map(lambda _: self.select(), range(300)))
        self.assertEqual(Counter(keys), {"a": 100, "b": 100, "c": 100})

    def test_select_does_not_mutate_provider_config(self):
        original = copy.deepcopy(self.provider)
        for _ in range(4):
            self.select()
        self.assertEqual(self.provider, original)

    def test_save_config_synchronizes_cursors_only_after_success(self):
        with patch("core.config_manager.save_config") as save, \
             patch("core.config_manager.provider_key_rotation", self.rotation):
            self.assertEqual(self.select(), "a")
            config_manager.save_config_data({"providers": [self.provider]})
            self.assertEqual(self.select(), "b")
            save.side_effect = OSError("cannot save")
            with self.assertRaises(OSError):
                config_manager.save_config_data({"providers": []})
            self.assertEqual(self.select(), "c")
            save.side_effect = None
            config_manager.save_config_data({"providers": []})
            self.assertEqual(self.select(), "a")

    def test_stale_fallback_snapshot_does_not_reset_current_key_cursor(self):
        stale = copy.deepcopy(self.provider)
        self.provider["keys"] = ["new-a", "new-b"]
        self.rotation.sync([self.provider])
        self.assertEqual(self.select(), "new-a")
        self.select(stale)
        self.assertEqual(self.select(), "new-b")

    def test_stale_disabled_snapshot_does_not_clear_enabled_cursor(self):
        stale = {**self.provider, "key_rotation_enabled": False}
        self.rotation.sync([self.provider])
        self.assertEqual(self.select(), "a")
        self.assertEqual(self.select(stale), "manual")
        self.assertEqual(self.select(), "b")

    def test_disabled_preserves_message_and_image_slot_indices(self):
        provider = {**self.provider, "base_url": "https://test.example", "key_rotation_enabled": False,
                    "active_key_index": 2, "active_message_key_index": 1}
        data = {"providers": [provider], "active_provider": "one", "active_image_provider": "one",
                "active_openai_providers": [{"provider_id": "one", "key_index": 0}],
                "active_image_providers": [{"provider_id": "one", "key_index": 1}]}
        with patch("core.config_manager.load_config_data", return_value=data):
            self.assertEqual(config_manager.get_active_base_url_and_key(request())[1], "b")
            self.assertEqual(config_manager.get_active_image_base_url_and_key(request())[1], "b")
            message = config_manager.get_active_openai_provider_configs()[0]
            self.assertEqual(self.rotation.select(request(), message["provider"], message["api_key"]), "a")
            data["active_image_providers"] = []
            self.assertEqual(config_manager.get_active_image_base_url_and_key(request())[1], "c")


if __name__ == "__main__":
    unittest.main()
