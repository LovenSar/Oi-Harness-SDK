"""ContextHandoff contract tests."""
from __future__ import annotations

import hashlib
import json
import unittest
from dataclasses import asdict

from oi_core.context_handoff import (
    ContextHandoff,
    ContextHandoffError,
    can_reuse_provider_cache,
)

_PERSISTED_PROVIDER_CACHE_NOTE = (
    "provider_cache句柄已为持久化安全降级，恢复时使用replay_prefix"
)
_PERSISTED_PROVIDER_CACHE_SUFFIX = f"；{_PERSISTED_PROVIDER_CACHE_NOTE}"


def make_handoff(**overrides):
    values = {
        "handoff_id": "handoff-1",
        "source_provider": "svip",
        "source_model_id": "deepseek-v4.1-flash-1214",
        "target_provider": "svip",
        "target_model_id": "deepseek-v4.1-flash-1214",
        "source_generation": 3,
        "sparse_intent_hash": "a" * 64,
        "context_digest_sha256": "b" * 64,
        "handoff_mode": "provider_cache",
        "cache_handle": "cache-opaque-1",
        "provider_cache_binding_sha256": "c" * 64,
        "cached_input_tokens": 8000,
        "uncached_input_tokens": 200,
        "context_window_tokens": 10000,
        "observed_ratio": 0.8,
        "threshold_ratio": 0.8,
        "reason": "context reached the handoff threshold",
    }
    if overrides.get("handoff_mode", values["handoff_mode"]) != "provider_cache":
        values["provider_cache_binding_sha256"] = ""
    values.update(overrides)
    return ContextHandoff(**values)


class ContextHandoffTests(unittest.TestCase):
    def test_same_provider_model_can_reuse_opaque_cache_handle(self):
        handoff = make_handoff()
        self.assertTrue(handoff.can_reuse_provider_cache())
        self.assertTrue(can_reuse_provider_cache(handoff))
        self.assertEqual(ContextHandoff.from_dict(asdict(handoff)), handoff)

    def test_provider_cache_serialization_downgrades_without_handle(self):
        handoff = make_handoff()
        payload = handoff.to_dict()
        expected = asdict(handoff)
        expected.update(
            handoff_mode="replay_prefix",
            cache_handle="",
            provider_cache_binding_sha256="",
            cached_input_tokens=0,
            uncached_input_tokens=8200,
            reason=(
                f"{handoff.reason}；"
                f"{_PERSISTED_PROVIDER_CACHE_NOTE}"
            ),
        )

        self.assertEqual(payload, expected)
        self.assertTrue(handoff.can_reuse_provider_cache())
        serialized = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn(handoff.cache_handle, serialized)

        restored = ContextHandoff.from_dict(json.loads(serialized))
        self.assertEqual(restored.handoff_mode, "replay_prefix")
        self.assertEqual(restored.cache_handle, "")
        self.assertEqual(restored.provider_cache_binding_sha256, "")
        self.assertEqual(restored.cached_input_tokens, 0)
        self.assertEqual(restored.uncached_input_tokens, 8200)
        self.assertFalse(restored.can_reuse_provider_cache())
        self.assertEqual(restored.to_dict(), payload)

    def test_provider_cache_reason_is_bounded_at_existing_limit(self):
        for reason_length in (4090, 4096):
            with self.subTest(reason_length=reason_length):
                reason = "r" * reason_length
                payload = make_handoff(reason=reason).to_dict()
                expected_reason = (
                    reason[: 4096 - len(_PERSISTED_PROVIDER_CACHE_SUFFIX)]
                    + _PERSISTED_PROVIDER_CACHE_SUFFIX
                )

                self.assertEqual(payload["reason"], expected_reason)
                self.assertEqual(len(payload["reason"]), 4096)
                self.assertTrue(payload["reason"].endswith(_PERSISTED_PROVIDER_CACHE_SUFFIX))

                restored = ContextHandoff.from_dict(
                    json.loads(json.dumps(payload, ensure_ascii=False))
                )
                self.assertEqual(restored.reason, expected_reason)
                self.assertEqual(restored.to_dict(), payload)

    def test_persisted_decoder_rejects_active_provider_cache_and_handle(self):
        handoff = make_handoff()
        with self.assertRaisesRegex(ContextHandoffError, "provider_cache"):
            ContextHandoff.from_persisted_dict(asdict(handoff))
        payload = handoff.to_dict()
        payload["cache_handle"] = "cache-opaque-injected"
        with self.assertRaisesRegex(ContextHandoffError, "cache_handle"):
            ContextHandoff.from_persisted_dict(payload)

    def test_persisted_decoder_accepts_downgraded_to_dict_payload(self):
        handoff = make_handoff()
        payload = json.loads(json.dumps(handoff.to_dict(), ensure_ascii=False))

        restored = ContextHandoff.from_persisted_dict(payload)

        self.assertEqual(restored.handoff_mode, "replay_prefix")
        self.assertEqual(restored.cache_handle, "")
        self.assertEqual(restored.cached_input_tokens, 0)
        self.assertEqual(restored.uncached_input_tokens, 8200)
        self.assertFalse(restored.can_reuse_provider_cache())
        self.assertEqual(restored.to_dict(), payload)

    def test_provider_cache_replay_reclassifies_cached_tokens(self):
        payload = make_handoff(
            cached_input_tokens=123,
            uncached_input_tokens=456,
        ).to_dict()

        self.assertEqual(payload["cached_input_tokens"], 0)
        self.assertEqual(payload["uncached_input_tokens"], 579)

    def test_cross_model_cache_handle_is_rejected(self):
        with self.assertRaises(ContextHandoffError):
            make_handoff(target_model_id="gpt-6.3-astra")
        handoff = make_handoff(
            target_model_id="gpt-6.3-astra", handoff_mode="sparse_projection", cache_handle="",
        )
        self.assertFalse(handoff.can_reuse_provider_cache())

    def test_replay_or_sparse_handoff_does_not_carry_cache_handle(self):
        for mode in ("replay_prefix", "sparse_projection"):
            with self.subTest(mode=mode):
                handoff = make_handoff(handoff_mode=mode, cache_handle="")
                payload = handoff.to_dict()
                self.assertEqual(payload["cache_handle"], "")
                self.assertNotIn("raw_tokens", payload)
                self.assertNotIn("messages", payload)
                self.assertNotIn("content", payload)

    def test_bounded_digest_round_trips_and_rejects_tampering(self):
        digest_text = "[COMPACTED CONTEXT]\n已完成读取授权文件。下一步检查校验结果。"
        handoff = make_handoff(
            handoff_mode="replay_prefix",
            cache_handle="",
            context_digest_sha256=hashlib.sha256(
                digest_text.encode("utf-8")).hexdigest(),
            context_digest_text=digest_text,
        )
        payload = handoff.to_dict()
        self.assertEqual(
            ContextHandoff.from_dict(payload).context_digest_text,
            digest_text,
        )
        tampered = dict(payload)
        tampered["context_digest_text"] = "[COMPACTED CONTEXT]\n篡改"
        with self.assertRaises(ContextHandoffError):
            ContextHandoff.from_dict(tampered)

    def test_legacy_payload_without_digest_text_remains_readable(self):
        payload = make_handoff().to_dict()
        payload.pop("context_digest_text")
        self.assertEqual(
            ContextHandoff.from_dict(payload).context_digest_text,
            "",
        )

    def test_legacy_payload_without_provider_binding_remains_readable(self):
        payload = make_handoff(handoff_mode="replay_prefix", cache_handle="").to_dict()
        payload.pop("provider_cache_binding_sha256")

        restored = ContextHandoff.from_dict(payload)

        self.assertEqual(restored.provider_cache_binding_sha256, "")

    def test_provider_cache_without_runtime_binding_is_not_reusable(self):
        handoff = make_handoff(provider_cache_binding_sha256="")

        self.assertFalse(handoff.can_reuse_provider_cache())
        self.assertFalse(can_reuse_provider_cache(handoff))

    def test_invalid_ratio_digest_and_counter_are_rejected(self):
        for update in (
            {"observed_ratio": 0.7},
            {"sparse_intent_hash": "A" * 64},
            {"cached_input_tokens": -1},
            {"source_generation": False},
        ):
            with self.subTest(update=update):
                with self.assertRaises(ContextHandoffError):
                    make_handoff(**update)


if __name__ == "__main__":
    unittest.main()
