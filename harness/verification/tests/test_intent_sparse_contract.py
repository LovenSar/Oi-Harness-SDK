"""意图稀疏小闭环契约的离线验收。"""
from __future__ import annotations

import unittest

from oi_core.intent_contract import IntentContractError, IntentSlice, can_merge_intent_slice


PARENT_HASH = "a" * 64


def make_slice(**overrides):
    values = {
        "intent_id": "intent-1",
        "parent_goal_id": "goal-1",
        "parent_intent_hash": PARENT_HASH,
        "step_id": "step-A",
        "objective": "读取已授权的artifact-A并生成校验文件",
        "authorization_scope": ("workspace/artifact-A",),
        "prohibitions": ("不得读取未授权路径",),
        "acceptance": "parts/A.json存在且SHA-256正确",
        "status": "pending",
        "evidence_refs": (),
        "unresolved": (),
        "next_action": "读取artifact-A",
        "generation": 2,
        "checkpoint_ref": "",
    }
    values.update(overrides)
    return IntentSlice(**values)


class IntentSliceTests(unittest.TestCase):
    def test_hash_is_stable_and_round_trips(self):
        first = make_slice()
        second = make_slice()
        self.assertEqual(first.intent_hash, second.intent_hash)
        self.assertEqual(IntentSlice.from_dict(first.to_dict()), first)

    def test_sparse_projection_has_only_allowlisted_fields(self):
        projection = make_slice().sparse_projection()
        self.assertEqual(set(projection), {
            "schema_version", "intent_id", "parent_goal_id", "parent_intent_hash", "step_id", "objective",
            "authorization_scope", "prohibitions", "acceptance", "status", "evidence_refs",
            "unresolved", "next_action", "generation", "checkpoint_ref", "intent_hash",
            "projection_version",
        })
        self.assertNotIn("raw_tool_output", projection)
        self.assertEqual(IntentSlice.from_dict(projection), make_slice())

    def test_invalid_fields_and_hash_are_rejected(self):
        for update in (
            {"objective": ""},
            {"authorization_scope": ()},
            {"prohibitions": ("z", "a")},
            {"prohibitions": ("a", "a")},
            {"intent_hash": "b" * 64},
            {"objective": "x" * 4097},
            {"authorization_scope": ("x" * 1025,)},
        ):
            with self.subTest(update=update):
                with self.assertRaises(IntentContractError):
                    make_slice(**update)
        payload = make_slice().to_dict()
        payload["authorization_scope"] = ["workspace/artifact-A"]
        self.assertEqual(IntentSlice.from_dict(payload).authorization_scope,
                         ("workspace/artifact-A",))

    def test_only_verified_evidenced_same_generation_slice_can_merge(self):
        verified = make_slice(status="verified", evidence_refs=("sha256:A",), next_action="")
        self.assertTrue(can_merge_intent_slice(verified, PARENT_HASH, 2))
        for update, parent_hash, generation in (
            ({"status": "active"}, PARENT_HASH, 2),
            ({"evidence_refs": ()}, PARENT_HASH, 2),
            ({"unresolved": ("missing verifier",)}, PARENT_HASH, 2),
            ({}, "b" * 64, 2),
            ({}, PARENT_HASH, 3),
            ({}, PARENT_HASH, False),
            ({}, PARENT_HASH, 2.0),
        ):
            with self.subTest(update=update, parent_hash=parent_hash, generation=generation):
                values = {"status": "verified", "evidence_refs": ("sha256:A",)}
                values.update(update)
                candidate = make_slice(**values)
                self.assertFalse(can_merge_intent_slice(candidate, parent_hash, generation))


if __name__ == "__main__":
    unittest.main()
