"""Provider store: layout persistence, key hygiene, model summaries."""
from __future__ import annotations

import json
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from oi_core.engine import AgentRuntime
from oi_core.model_capabilities import resolve_model_capabilities
from harness.tools.web_chat.anthropic_adapter import AnthropicMessagesAdapter
from harness.tools.web_chat.model import OpenAIChatAdapter
from harness.tools.web_chat.server import ChatSession

from harness.tools.web_chat.providers import (
    PROVIDER_SCHEMA_VERSION,
    ProviderStore,
    model_summary,
)


class ProviderStoreTests(unittest.TestCase):
    def test_openai_interrupt_closes_active_response_and_is_idempotent(self):
        adapter = OpenAIChatAdapter(
            base_url="http://gateway.invalid/v1", model="model",
            api_key="test-key", stream=False,
        )
        response = Mock()
        stream = Mock()
        socket = Mock()
        stream.get_extra_info.return_value = socket
        response.extensions = {"network_stream": stream}
        adapter._track_response(response)

        self.assertTrue(adapter.interrupt())
        socket.shutdown.assert_called_once()
        stream.close.assert_called_once()
        response.close.assert_called_once()
        self.assertIsNone(adapter._active_response)
        self.assertTrue(adapter._consume_interrupted(response))
        self.assertFalse(adapter.interrupt())

    def test_schema_version_and_legacy_layout_are_normalized_without_secrets(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "providers.json"
            path.write_text(json.dumps({
                "active": "legacy",
                "providers": [{
                    "id": "legacy",
                    "name": "Legacy",
                    "base_url": "http://legacy.invalid/v1",
                    "model": "legacy-model",
                    "api_format": "openai",
                    "api_key": "test-secret",
                    "token": "test-secret",
                    "password": "test-secret",
                }],
            }), encoding="utf-8")
            store = ProviderStore(Path(tmp), default_base_url="http://gw/v1",
                                  default_model="m1")
            self.assertEqual(store.active.id, "legacy")

            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(raw["schema_version"], PROVIDER_SCHEMA_VERSION)
            self.assertEqual(set(raw["providers"][0]), {
                "id", "name", "base_url", "model", "api_format"})
            serialized = json.dumps(raw)
            for field in ("api_key", "token", "password", "test-secret"):
                self.assertNotIn(field, serialized)

    def test_unknown_provider_schema_discards_old_providers(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "providers.json"
            path.write_text(json.dumps({
                "schema_version": 99,
                "active": "legacy",
                "providers": [{
                    "id": "legacy",
                    "base_url": "http://legacy.invalid/v1",
                    "model": "legacy-model",
                    "api_format": "openai",
                }],
            }), encoding="utf-8")
            store = ProviderStore(Path(tmp), default_base_url="http://gw/v1",
                                  default_model="m1")
            self.assertEqual(store.active.id, "default")
            self.assertIsNone(store.get("legacy"))
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(raw["schema_version"], PROVIDER_SCHEMA_VERSION)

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


class WindowSelectionTests(unittest.TestCase):
    catalog = {"data": [{"id": "a", "context_length": 512000},
                       {"id": "b", "limit": {"context": 4096}},
                       {"id": "bad", "context_window": False}]}

    def test_sdk_uses_exact_model_and_reuses_successful_discovery(self):
        adapter = OpenAIChatAdapter(base_url="http://mock.invalid/v1", model="a")
        with patch.object(adapter, "_get_json", return_value=self.catalog) as fetch:
            for name, size in [("a", 512000), ("a", 512000), ("b", 4096), ("ab", None)]:
                adapter.model = name
                runtime = AgentRuntime(adapter, object(), [])
                self.assertEqual(runtime.context_window_tokens, size)
            self.assertEqual(fetch.call_count, 3)
            self.assertIsNone(adapter.capabilities)
        self.assertEqual(model_summary(self.catalog["data"][1])["context_window"], 4096)

    def test_partial_metadata_preserves_tools_but_respects_explicit_false(self):
        for cls in (OpenAIChatAdapter, AnthropicMessagesAdapter):
            adapter = cls(base_url="http://mock.invalid/v1", model="a", stream=False)
            adapter.tool_schemas = [{"type": "function", "function": {
                "name": "sum", "description": "sum", "parameters": {"type": "object"}}}]
            for flags in ({}, {"supports_tools": False}, {"supports_tools": True}):
                entry = dict(id="a", context_length=4096, **flags)
                with patch.object(adapter, "_get_json", return_value={"data": [entry]}):
                    self.assertEqual(adapter.discover().context_window_tokens, 4096)
                messages = [{"role": "user", "content": "hi"}]
                if cls is AnthropicMessagesAdapter:
                    payload = adapter._payload(messages, None, None)
                else:
                    with patch.object(adapter, "_post", return_value={"choices": []}) as post:
                        adapter.complete(messages)
                        payload = post.call_args.args[0]
                self.assertEqual("tools" in payload, flags.get("supports_tools", True))

    @patch.dict(os.environ, {"OI_WEB_MAX_TOKENS": "", "LLM_MAX_TOKENS": ""})
    def test_provider_change_invalidates_old_limits_and_respects_compact_override(self):
        adapter = OpenAIChatAdapter(base_url="http://one.invalid/v1", model="a")
        default = adapter.output_token_limit
        with patch.object(adapter, "_get_json", side_effect=[
            {"data": [{"id": "a", "context_length": 32000, "max_output_tokens": 600}]},
            {"data": [{"id": "a", "context_length": 3000}]},
        ]):
            first = AgentRuntime(adapter, object(), [], compact_budget_tokens=10000)
            self.assertEqual((first.compact_budget_tokens, adapter.output_token_limit), (10000, 600))
            adapter.base_url = "http://two.invalid/v1"
            pinned = AgentRuntime(adapter, object(), [], context_window_tokens=8000)
            self.assertEqual(pinned.model.output_token_limit, default)
            second = AgentRuntime(adapter, object(), [], compact_budget_tokens=10000)
            self.assertEqual((second.context_window_tokens, second.compact_budget_tokens), (3000, 3000))
            self.assertEqual(adapter.output_token_limit, default)

    def test_runtime_cannot_bind_an_adapter_to_the_previous_window(self):
        entered, release, binding = threading.Event(), threading.Event(), threading.Event()
        with TemporaryDirectory() as td, patch.object(
                OpenAIChatAdapter, "_get_json", return_value=self.catalog) as fetch:
            chat = ChatSession(Path(td), model="a", use_journal=False, base_url="http://mock.invalid/v1")

            def delayed(path):
                entered.set()
                release.wait(5)
                return self.catalog

            def bind():
                binding.set()
                return chat._runtime([])

            fetch.side_effect = delayed
            try:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    switch = pool.submit(chat.select_model, "b")
                    self.assertTrue(entered.wait(3))
                    pending = pool.submit(bind)
                    self.assertTrue(binding.wait(3))
                    self.assertFalse(pending.done())
                    release.set()
                    self.assertEqual(switch.result(3)["context_window_tokens"], 4096)
                    runtime = pending.result(3)
                    self.assertEqual((runtime.model.model, runtime.context_window_tokens), ("b", 4096))
            finally:
                release.set()
                chat.close()

    def test_chat_recomputes_window_and_handles_bad_or_unavailable_catalog(self):
        with TemporaryDirectory() as td, patch.object(
                OpenAIChatAdapter, "_get_json", return_value=self.catalog) as fetch:
            chat = ChatSession(Path(td), base_url="http://mock.invalid/v1", model="a", use_journal=False)
            try:
                for name, window, budget in [
                    ("a", 512000, 512000), ("b", 4096, 4096), ("bad", 32000, 16000),
                ]:
                    if name != "a":
                        chat.select_model(name)
                    rt = chat._runtime([])
                    self.assertEqual((rt.context_window_tokens, rt.compact_budget_tokens), (window, budget))
                    self.assertEqual(chat.snapshot()["context_window_tokens"], window)
                self.assertEqual(fetch.call_count, 3)
                fetch.side_effect = TimeoutError
                chat.select_model("a")
                self.assertEqual((chat.context_window, chat.compact_budget), (32000, 16000))
            finally:
                chat.close()

    def test_chat_pins_explicit_budgets_across_model_changes(self):
        with TemporaryDirectory() as td, patch.object(
                OpenAIChatAdapter, "_get_json", return_value=self.catalog):
            chat = ChatSession(Path(td), model="a", context_window=3000, compact_budget=2000,
                               use_journal=False, base_url="http://mock.invalid/v1")
            try:
                chat.select_model("b")
                self.assertEqual(chat.capabilities.context_window_tokens, 4096)
                self.assertEqual((chat.context_window, chat.compact_budget), (3000, 2000))
                self.assertEqual(chat.snapshot()["capabilities"]["catalog_window_tokens"], 4096)
                chat.capabilities = resolve_model_capabilities(
                    catalog={"supports_tools": True}, assumed={"context_window_tokens": 3000})
                self.assertIsNone(chat.snapshot()["capabilities"]["catalog_window_tokens"])
            finally:
                chat.close()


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

    def test_opencode_nested_catalog_summary_preserves_capabilities(self):
        item = {
            "id": "deepseek-v4.1-flash",
            "name": "DeepSeek V4.1 Flash 1214",
            "owned_by": "opencode",
            "modalities": {
                "input": ["text", "image/png"],
                "output": ["text"],
            },
            "capabilities": {
                "tools": {"supported": True},
                "reasoning": {
                    "supported": True,
                    "effort": ["low", "high", "max"],
                },
            },
            "limit": {"context": 1000000, "output": 384000},
        }
        summary = model_summary(item)
        self.assertEqual(summary["display_name"], "DeepSeek V4.1 Flash 1214")
        self.assertEqual(summary["context_window"], 1000000)
        self.assertEqual(summary["max_output_tokens"], 384000)
        self.assertTrue(summary["tools"])
        self.assertTrue(summary["reasoning"])
        self.assertTrue(summary["vision"])
        self.assertEqual(summary["reasoning_levels"], ["low", "high", "max"])


class OpenCodeConfigTests(unittest.TestCase):
    def test_defaults_use_opencode_and_stable_gateway_header(self):
        with patch.dict(os.environ, {}, clear=True):
            adapter = OpenAIChatAdapter(stream=False)
            self.assertEqual(
                adapter.base_url,
                "https://opencode.ai/inference/go/openai/v1",
            )
            self.assertEqual(adapter.model, "deepseek-v4.1-flash")
            self.assertEqual(adapter.reasoning_effort, "low")
            first = adapter._request_headers()
            second = adapter._request_headers()
            self.assertTrue(first["x-opencode-session"])
            self.assertEqual(first["x-opencode-session"], second["x-opencode-session"])

        local = OpenAIChatAdapter(
            base_url="http://127.0.0.1:3425/v1", model="local", stream=False)
        self.assertNotIn("x-opencode-session", local._request_headers())

    def test_llm_environment_maps_to_adapter_without_splitting_provider_group(self):
        env = {
            "LLM_BASE_URL": "https://opencode.ai/inference/go/openai/v1/",
            "LLM_MODEL": "deepseek-v4.1-flash",
            "LLM_API_KEY": "unit-test-key",
            "LLM_TIMEOUT": "240",
            "LLM_MAX_TOKENS": "128000",
            "LLM_REASONING_EFFORT": "max",
        }
        with patch.dict(os.environ, env, clear=True):
            adapter = OpenAIChatAdapter(stream=False)
            self.assertEqual(
                adapter.base_url,
                "https://opencode.ai/inference/go/openai/v1",
            )
            self.assertEqual(adapter.model, "deepseek-v4.1-flash")
            self.assertEqual(adapter.api_key, "unit-test-key")
            self.assertEqual(adapter.timeout, 240.0)
            self.assertEqual(adapter.output_token_limit, 128000)
            self.assertEqual(adapter.reasoning_effort, "max")

        with patch.dict(
            os.environ,
            {
                "OI_WEB_BASE_URL": "https://web.example/v1",
                "LLM_BASE_URL": "https://llm.example/v1",
                "LLM_MODEL": "llm-only-model",
            },
            clear=True,
        ):
            adapter = OpenAIChatAdapter(stream=False)
            self.assertEqual(adapter.base_url, "https://web.example/v1")
            self.assertEqual(adapter.model, "deepseek-v4.1-flash")

    def test_invalid_persisted_provider_is_skipped_instead_of_mixed(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "providers.json"
            path.write_text(json.dumps({
                "active": "broken",
                "providers": [{
                    "id": "broken",
                    "base_url": "http://127.0.0.1:3425/v1",
                    "model": "",
                    "api_format": "openai",
                }],
            }), encoding="utf-8")
            store = ProviderStore(
                Path(tmp),
                default_base_url="https://opencode.ai/inference/go/openai/v1",
                default_model="deepseek-v4.1-flash",
            )
            self.assertEqual(store.active.id, "default")
            self.assertEqual(
                store.active.base_url,
                "https://opencode.ai/inference/go/openai/v1",
            )
            self.assertEqual(store.active.model, "deepseek-v4.1-flash")

    def test_corrupt_default_cannot_fall_back_to_old_custom_provider(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "providers.json"
            path.write_text(json.dumps({
                "active": "default",
                "providers": [
                    {
                        "id": "default",
                        "base_url": "http://127.0.0.1:3425/v1",
                        "model": "",
                        "api_format": "openai",
                    },
                    {
                        "id": "legacy",
                        "base_url": "http://legacy.invalid/v1",
                        "model": "old-model",
                        "api_format": "openai",
                    },
                ],
            }), encoding="utf-8")
            store = ProviderStore(
                Path(tmp),
                default_base_url="https://opencode.ai/inference/go/openai/v1",
                default_model="deepseek-v4.1-flash",
            )
            self.assertEqual(store.active.id, "default")
            self.assertEqual(
                store.active.base_url,
                "https://opencode.ai/inference/go/openai/v1",
            )
            self.assertEqual(store.active.model, "deepseek-v4.1-flash")
            self.assertEqual(store.active.name, "OpenCode Go")

    def test_chat_session_forwards_reasoning_effort_to_adapter(self):
        with TemporaryDirectory() as tmp, patch.object(
                OpenAIChatAdapter, "_get_json", return_value={"data": []}):
            chat = ChatSession(
                Path(tmp), base_url="https://opencode.ai/inference/go/openai/v1",
                model="deepseek-v4.1-flash", use_journal=False,
                reasoning_effort="max")
            try:
                self.assertEqual(chat.reasoning_effort, "max")
                self.assertEqual(chat.adapter.reasoning_effort, "max")
            finally:
                chat.close()

    def test_provider_change_never_silently_downgrades_max(self):
        catalog = {"data": [{
            "id": "limited",
            "reasoning_levels": ["low", "high"],
        }]}
        with TemporaryDirectory() as tmp, patch.object(
                OpenAIChatAdapter, "_get_json", return_value=catalog):
            chat = ChatSession(
                Path(tmp), base_url="https://opencode.ai/inference/go/openai/v1",
                model="deepseek-v4.1-flash", use_journal=False,
                reasoning_effort="max")
            try:
                result = chat.select_model("limited")
                self.assertEqual(chat.reasoning_effort, "max")
                self.assertEqual(chat.adapter.reasoning_effort, "max")
                self.assertIn("does not advertise", result.get("warning", ""))
                rejected = chat.set_settings({"reasoning_effort": "max"})
                self.assertIn("supports", rejected.get("error", ""))
            finally:
                chat.close()


if __name__ == "__main__":
    unittest.main()
