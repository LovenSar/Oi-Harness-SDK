"""Provider store: layout persistence, key hygiene, model summaries."""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from harness.tools.web_chat.providers import ProviderStore, model_summary


class ProviderStoreTests(unittest.TestCase):
    def test_default_provider_is_created_and_layout_omits_the_key(self):
        with TemporaryDirectory() as tmp:
            store = ProviderStore(Path(tmp), default_base_url="http://gw/v1",
                                  default_model="m1")
            active = store.active
            active.api_key = "secret-key-1234"
            store.save()

            raw = json.loads((Path(tmp) / "providers.json").read_text(encoding="utf-8"))
            self.assertEqual(raw["active"], "default")
            self.assertEqual(raw["providers"][0]["base_url"], "http://gw/v1")
            self.assertNotIn("secret-key-1234", json.dumps(raw))
            self.assertNotIn("api_key", raw["providers"][0])

    def test_add_select_update_remove(self):
        with TemporaryDirectory() as tmp:
            store = ProviderStore(Path(tmp), default_base_url="http://gw/v1",
                                  default_model="m1")
            added = store.add("second", "http://other/v1/", api_key="k", model="m2")
            self.assertEqual(added.base_url, "http://other/v1")
            self.assertEqual(store.active_id, added.id)

            store.update(added.id, name="renamed")
            self.assertEqual(store.active.name, "renamed")

            self.assertTrue(store.remove(added.id))
            self.assertEqual(store.active_id, "default")
            self.assertFalse(store.remove("default"))

    def test_reload_keeps_layout_but_not_keys(self):
        with TemporaryDirectory() as tmp:
            first = ProviderStore(Path(tmp), default_base_url="http://gw/v1",
                                  default_model="m1")
            first.active.api_key = "k"
            first.update("default", model="m9")
            second = ProviderStore(Path(tmp), default_base_url="http://gw/v1",
                                   default_model="m1")
            self.assertEqual(second.active.model, "m9")
            self.assertEqual(second.active.api_key, "")

    def test_public_view_never_contains_the_key(self):
        with TemporaryDirectory() as tmp:
            store = ProviderStore(Path(tmp), default_base_url="http://gw/v1",
                                  default_model="m1")
            store.active.api_key = "secret-key-9999"
            payload = json.dumps(store.snapshot())
            self.assertNotIn("secret-key-9999", payload)
            self.assertIn("9999", payload)


class ModelSummaryTests(unittest.TestCase):
    def test_capability_flags(self):
        item = {
            "id": "workbuddy/glm-5.4",
            "display_name": "GLM-5.4",
            "owned_by": "workbuddy",
            "context_window": 512000,
            "max_output_tokens": 128000,
            "reasoning": True,
            "reasoning_levels": ["low", "high", "max"],
            "tool_call": True,
            "modalities": {"input": ["text", "image"]},
        }
        summary = model_summary(item)
        self.assertEqual(summary["provider"], "workbuddy")
        self.assertTrue(summary["vision"])
        self.assertTrue(summary["reasoning"])
        self.assertTrue(summary["tools"])
        self.assertEqual(summary["reasoning_levels"], ["low", "high", "max"])

    def test_object_reasoning_levels_are_flattened(self):
        summary = model_summary({
            "id": "m", "supported_reasoning_levels": [{"effort": "low"},
                                                      {"effort": "xhigh"}]})
        self.assertEqual(summary["reasoning_levels"], ["low", "xhigh"])


if __name__ == "__main__":
    unittest.main()
