"""V-01：CTF 域内工具规格、校验与多选判题落在 adapters/ctf，内核表不含域内工具。"""
from __future__ import annotations

import unittest

from adapters.ctf.tools import (
    CTF_TOOL_SPECS,
    merged_tool_specs,
    validate_ctf_call,
)
from adapters.ctf.verifier import CtfLocalVerifier
from oi_core.tools import TOOL_SPECS


class KernelTableBoundaryTests(unittest.TestCase):
    def test_kernel_table_has_no_ctf_tools(self):
        for name in ("submit_flag", "record_answer", "kb_search",
                     "read_case_dossier", "fleet_status"):
            self.assertNotIn(name, TOOL_SPECS)

    def test_ctf_table_carries_domain_capabilities(self):
        self.assertEqual(CTF_TOOL_SPECS["submit_flag"].capabilities,
                         ("platform.submit",))
        self.assertEqual(CTF_TOOL_SPECS["record_answer"].capabilities,
                         ("answer.record",))
        self.assertEqual(CTF_TOOL_SPECS["fleet_status"].capabilities,
                         ("fleet.read",))

    def test_merge_keeps_kernel_and_ctf_specs(self):
        merged = merged_tool_specs(TOOL_SPECS)
        self.assertIn("bash", merged)
        self.assertIn("submit_flag", merged)
        self.assertIn("kb_search", merged)


class CtfCallValidationTests(unittest.TestCase):
    def test_legal_submit_flag_passes(self):
        self.assertIsNone(validate_ctf_call(
            {"tool": "submit_flag", "flag": "FLAG{x}"}))

    def test_legal_record_answer_passes(self):
        self.assertIsNone(validate_ctf_call(
            {"tool": "record_answer", "answer": "a01"}))

    def test_legal_kb_search_passes(self):
        self.assertIsNone(validate_ctf_call(
            {"tool": "kb_search", "query": "tomcat"}))

    def test_rejects_unexpected_argument(self):
        error = validate_ctf_call(
            {"tool": "kb_search", "query": "x", "admin": True})
        self.assertIn("unexpected argument(s)", error)

    def test_rejects_wrong_required_type(self):
        error = validate_ctf_call(
            {"tool": "read_case_dossier", "challenge_id": 7})
        self.assertIn("challenge_id must be text", error)

    def test_rejects_empty_submission_text(self):
        error = validate_ctf_call({"tool": "submit_flag"})
        self.assertIn("needs flag/answer text", error)

    def test_rejects_non_text_question_id(self):
        error = validate_ctf_call(
            {"tool": "record_answer", "answer": "a", "question_id": 9})
        self.assertIn("question_id must be text", error)

    def test_rejects_bad_kb_category(self):
        error = validate_ctf_call(
            {"tool": "kb_search", "query": "x", "category": "nope"})
        self.assertIn("category", error)


class CtfMultiSelectVerifierTests(unittest.TestCase):
    def setUp(self):
        self.task = {"questions": [
            {"id": "technique", "mode": "multi_select",
             "choices": ["ssrf", "lfi"], "expected_answer": ["ssrf", "lfi"]}]}

    def test_set_comparison_accepts_reordered_answer(self):
        verdict = CtfLocalVerifier(self.task).verify("technique", ["lfi", "ssrf"])
        self.assertEqual(verdict.status, "accepted")

    def test_set_comparison_rejects_missing_choice(self):
        verdict = CtfLocalVerifier(self.task).verify("technique", ["ssrf"])
        self.assertEqual(verdict.status, "rejected")

    def test_csv_string_answer_is_split_as_a_set(self):
        verdict = CtfLocalVerifier(self.task).verify("technique", "lfi,ssrf")
        self.assertEqual(verdict.status, "accepted")


if __name__ == "__main__":
    unittest.main()
