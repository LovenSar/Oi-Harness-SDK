"""ContextHandoff contract tests."""
from __future__ import annotations

import unittest

from oi_core.context_handoff import (
    ContextHandoff,
    ContextHandoffError,
    can_reuse_provider_cache,
)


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
        "cached_input_tokens": 8000,
        "uncached_input_tokens": 200,
        "context_window_tokens": 10000,
        "observed_ratio": 0.8,
        "threshold_ratio": 0.8,
        "reason": "context reached the handoff threshold",
    }
    values.update(overrides)
    return ContextHandoff(**values)


class ContextHandoffTests(unittest.TestCase):
    def test_same_provider_model_can_reuse_opaque_cache_handle(self):
        handoff = make_handoff()
        self.assertTrue(handoff.can_reuse_provider_cache())
        self.assertTrue(can_reuse_provider_cache(handoff))
        self.assertEqual(ContextHandoff.from_dict(handoff.to_dict()), handoff)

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
