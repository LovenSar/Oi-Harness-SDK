"""Local v2 runtime primitives: state, plan hints, and replan triggers."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

from agent_runtime.artifacts import spill_output
from agent_runtime.context import (SUMMARY_PREFIX, compact_messages,
                                   summary_budget_chars)
from agent_runtime.planner import format_plan, initial_plan, should_replan, weakness_hint
from agent_runtime.skills import format_skills, select_skills
from agent_runtime.state import PlanStep, RuntimeState
from agent_runtime.tools import TOOL_SPECS, format_catalog, validate_tool_call
from types import SimpleNamespace

from agent_runtime.contracts import DomainOutcome, ProtocolError
from agent_runtime.domains.ctf import receipt_is_correct
from agent_runtime.verifier import (LocalVerifier, ReproductionVerifier,
                                    VerifierDecision, answer_error,
                                    is_placeholder_flag, iter_flag_candidates,
                                    normalize_answer, select_verifier,
                                    submission_value)
from adapters.ctf.verifier import FlagRetainedValuePolicy

# Domain values survive compaction only through the domain's own policy.
CTF_RETAINED = FlagRetainedValuePolicy()


class RuntimeStateTests(unittest.TestCase):
    def test_state_round_trip_preserves_plan_and_evidence(self):
        state = RuntimeState(challenge_id="C1", turn=3, request_attempts=7,
                             accounted_model_tokens=120,
                             reserved_model_tokens=30,
                             budget_accounting_version=1,
                             budget_max_request_attempts=20,
                             budget_max_model_tokens=1000,
                             run_timeout_seconds=600,
                             run_deadline_epoch=1900000000,
                             runtime_journal_session_id="ctf-session-1",
                             pending_reconciliation=[{
                                 "call_id": "call-1", "tool_name": "submit_flag",
                                 "arguments": {"question_id": "flag"},
                             }])
        state.plan = [PlanStep("recon", "map"), PlanStep("probe", "test")]
        state.mark_step("recon", "done", "port 80 open")
        state.note_observation("http 200")
        state.note_failure("timeout")
        state.mark_progress()
        restored = RuntimeState.from_dict(json.loads(json.dumps(state.to_dict())))
        self.assertEqual(restored.challenge_id, "C1")
        self.assertEqual(restored.plan[0].status, "done")
        self.assertEqual(restored.plan[0].evidence, ["port 80 open"])
        self.assertEqual(restored.observations, ["http 200"])
        self.assertEqual(restored.failures, ["timeout"])
        self.assertEqual(restored.last_progress_turn, 3)
        self.assertEqual(restored.request_attempts, 7)
        self.assertEqual(restored.accounted_model_tokens, 120)
        self.assertEqual(restored.reserved_model_tokens, 30)
        self.assertEqual(restored.budget_max_model_tokens, 1000)
        self.assertEqual(restored.run_timeout_seconds, 600)
        self.assertEqual(restored.run_deadline_epoch, 1900000000)
        self.assertEqual(restored.runtime_journal_session_id, "ctf-session-1")
        self.assertEqual(restored.pending_reconciliation[0]["call_id"], "call-1")

    def test_state_rejects_incomplete_or_invalid_run_deadline(self):
        with self.assertRaisesRegex(ValueError, "saved together"):
            RuntimeState(run_timeout_seconds=60)
        with self.assertRaisesRegex(ValueError, "non-negative finite"):
            RuntimeState(run_timeout_seconds=60, run_deadline_epoch=float("inf"))
        unlimited = RuntimeState(run_timeout_seconds=0, run_deadline_epoch=0)
        self.assertEqual(unlimited.run_timeout_seconds, 0)
        with self.assertRaisesRegex(ValueError, "list of objects"):
            RuntimeState.from_dict({"pending_reconciliation": ["invalid"]})

    def test_legacy_state_has_no_budget_accounting_version(self):
        restored = RuntimeState.from_dict({"challenge_id": "legacy", "turn": 4})

        self.assertEqual(restored.budget_accounting_version, 0)
        self.assertEqual(restored.request_attempts, 0)

    def test_state_write_is_readable_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "runtime_state.json"
            state = RuntimeState(challenge_id="C2", turn=2)
            state.write(path)
            value = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(value["challenge_id"], "C2")
        self.assertEqual(value["runtime"], "core")

    def test_state_write_fsyncs_before_replace_and_propagates_failure(self):
        order = []
        real_fsync, real_replace = os.fsync, os.replace

        def fsync(fd):
            order.append("fsync")
            return real_fsync(fd)

        def replace(src, dst):
            order.append("replace")
            return real_replace(src, dst)

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "runtime_state.json"
            with mock.patch("oi_core.state.os.fsync", side_effect=fsync), \
                    mock.patch("oi_core.state.os.replace", side_effect=replace):
                RuntimeState(challenge_id="C2").write(path)
            self.assertEqual(order[:2], ["fsync", "replace"])
            self.assertTrue(path.is_file())
            with mock.patch("oi_core.state.os.fsync", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    RuntimeState(challenge_id="C3").write(path)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["challenge_id"], "C2")


class ArtifactTests(unittest.TestCase):
    def test_short_output_is_returned_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            text, path = spill_output("short", Path(temporary), "bash", 1)
        self.assertEqual(text, "short")
        self.assertIsNone(path)

    def test_long_output_is_spilled_and_linked(self):
        with tempfile.TemporaryDirectory() as temporary:
            text, path = spill_output("x" * 6000, Path(temporary), "bash", 3, limit=1000)
            self.assertIsNotNone(path)
            self.assertTrue(path.is_file())
            self.assertIn("full output", text)
            self.assertTrue(text.startswith("[full output:"))
            self.assertEqual(path.read_text(encoding="utf-8"), "x" * 6000)

    def test_repeated_spills_do_not_overwrite_each_other(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first, first_path = spill_output("a" * 6000, root, "bash", 3)
            second, second_path = spill_output("b" * 6000, root, "bash", 3)
            self.assertNotEqual(first_path, second_path)
            self.assertEqual(first_path.read_text(encoding="utf-8"), "a" * 6000)
            self.assertEqual(second_path.read_text(encoding="utf-8"), "b" * 6000)


class ContextTests(unittest.TestCase):
    def test_compaction_preserves_instruction_block_and_initial_user_request(self):
        messages = [
            {"role": "system", "content": "system constraints"},
            {"role": "developer", "content": "developer constraints"},
            {"role": "user", "content": "Initial task: preserve exact scope and acceptance criteria."},
        ]
        messages.extend({"role": "assistant" if index % 2 else "user",
                         "content": f"history-{index}"}
                        for index in range(30))
        messages.append({"role": "user", "content": "newest request"})

        compacted, summary = compact_messages(
            messages, max_messages=5, keep_recent=3, retained=CTF_RETAINED)

        self.assertEqual(compacted[:3], messages[:3])
        self.assertTrue(compacted[3]["content"].startswith(SUMMARY_PREFIX))
        self.assertEqual(compacted[-1], messages[-1])
        self.assertIn("history-0", summary)
        self.assertIn("notes.md", summary)

        compacted_again, second_summary = compact_messages(
            compacted, max_messages=5, keep_recent=2, retained=CTF_RETAINED,
        )
        self.assertEqual(compacted_again[:3], messages[:3])
        self.assertEqual(sum(str(message.get("content", "")).startswith(SUMMARY_PREFIX)
                             for message in compacted_again), 1)
        self.assertTrue(second_summary.startswith(SUMMARY_PREFIX))
        self.assertEqual(second_summary.count("notes.md"), 1)

    def test_compaction_keeps_system_and_recent_messages(self):
        messages = [{"role": "system", "content": "system"}]
        for index in range(30):
            messages.append({"role": "assistant", "content": f"call {index}"})
            messages.append({"role": "user", "content": f"Result: output {index}"})
        compacted, summary = compact_messages(messages, max_messages=10, keep_recent=4)
        self.assertEqual(compacted[0], messages[0])
        self.assertTrue(compacted[1]["content"].startswith(SUMMARY_PREFIX))
        self.assertEqual(compacted[-1], messages[-1])
        self.assertIn("call 0", summary)
        self.assertLessEqual(len(compacted), 6)

    def test_compaction_does_not_duplicate_existing_summary_prefix(self):
        messages = [{"role": "system", "content": "system"},
                    {"role": "user", "content": SUMMARY_PREFIX + "\n- old"},
                    {"role": "assistant", "content": "new call"},
                    {"role": "user", "content": "Result: new"}]
        compacted, summary = compact_messages(messages, max_messages=3, keep_recent=2)
        self.assertEqual(summary.count(SUMMARY_PREFIX), 1)
        self.assertEqual(sum(1 for message in compacted
                             if str(message.get("content", "")).startswith(SUMMARY_PREFIX)), 1)
        unchanged, summary = compact_messages(messages, max_messages=3, keep_recent=10)
        self.assertEqual(unchanged, messages)
        self.assertEqual(summary, "")

    def test_compaction_keeps_native_tool_call_batches_whole(self):
        messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "old request"},
            {"role": "assistant", "tool_calls": [
                {"id": "c1", "type": "function"},
                {"id": "c2", "type": "function"},
            ]},
            {"role": "tool", "tool_call_id": "c1", "content": "first result"},
            {"role": "tool", "tool_call_id": "c2", "content": "second result"},
            {"role": "assistant", "content": "finished"},
            {"role": "user", "content": "recent request"},
            {"role": "assistant", "content": "recent answer"},
        ]

        compacted, _ = compact_messages(messages, max_messages=5, keep_recent=4)
        self.assertFalse(any(message.get("tool_calls") for message in compacted))

        compacted, _ = compact_messages(messages, max_messages=5, keep_recent=6)
        call_ids = {call["id"] for message in compacted
                    for call in message.get("tool_calls", [])}
        result_ids = {message["tool_call_id"] for message in compacted
                      if message.get("role") == "tool"}
        self.assertEqual(call_ids, {"c1", "c2"})
        self.assertEqual(result_ids, call_ids)

    def test_compaction_preserves_an_unfinished_tool_call_group(self):
        messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "old request"},
            {"role": "assistant", "tool_calls": [{"id": "pending", "type": "function"}]},
            {"role": "user", "content": "more context"},
            {"role": "assistant", "content": "pending response"},
        ]
        compacted, _ = compact_messages(messages, max_messages=3, keep_recent=2)
        self.assertTrue(any(message.get("tool_calls") for message in compacted))

    def test_compaction_keeps_a_flag_found_in_folded_history(self):
        messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "find the flag"},
            {"role": "user",
             "content": 'Result:\n[tool_result call_id=a name=bash status=completed]\n'
                        '{"ok":true,"note":"rotation_flag=FLAG{cad5f52c4863291f}"}'},
        ]
        messages.extend({"role": "assistant" if index % 2 else "user",
                         "content": f"noise-{index} " + "x" * 300}
                        for index in range(30))

        compacted, summary = compact_messages(
            messages, max_messages=5, keep_recent=10, summary_chars=1200)

        self.assertIn("FLAG{cad5f52c4863291f}", summary)
        self.assertLessEqual(len(summary), 1200)
        self.assertIn("FLAG{cad5f52c4863291f}", compacted[2]["content"])

    def test_compaction_keeps_a_flag_despite_a_full_previous_summary(self):
        old_summary = SUMMARY_PREFIX + "\n" + "- user: " + "y" * 4000
        messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "find the flag"},
            {"role": "user", "content": old_summary},
            {"role": "user", "content": "Result: FLAG{d41d8cd98f00b204}"},
            {"role": "assistant", "content": "still exploring"},
            {"role": "user", "content": "recent request"},
            {"role": "assistant", "content": "recent answer"},
        ]

        compacted, summary = compact_messages(
            messages, max_messages=3, keep_recent=2, summary_chars=1000)

        self.assertIn("FLAG{d41d8cd98f00b204}", summary)
        self.assertIn("FLAG{d41d8cd98f00b204}", compacted[2]["content"])
        self.assertLessEqual(len(summary), 1000)
        self.assertLess(summary.count(SUMMARY_PREFIX), 2)

    def test_summary_budget_scales_with_the_context_window(self):
        self.assertGreaterEqual(summary_budget_chars(1000), 200)
        self.assertEqual(summary_budget_chars(262144), 52428)
        with self.assertRaises(ValueError):
            summary_budget_chars(0)

    def test_a_window_sized_budget_keeps_more_folded_lines(self):
        messages = [{"role": "system", "content": "system"},
                    {"role": "user", "content": "task"}]
        for index in range(80):
            messages.append({"role": "assistant", "content": f"call {index}"})
            messages.append({"role": "user", "content": "result " + "x" * 280})

        _, default_summary = compact_messages(messages, max_messages=1, keep_recent=2)
        _, wide_summary = compact_messages(
            messages, max_messages=1, keep_recent=2,
            summary_chars=summary_budget_chars(262144))

        self.assertLessEqual(len(default_summary), 4000)
        self.assertGreater(len(wide_summary), 4000)
        self.assertNotIn("- assistant: call 0", default_summary)
        self.assertIn("- assistant: call 0", wide_summary)
        self.assertIn("- assistant: call 78", wide_summary)

    def test_compaction_keeps_at_most_eight_flag_candidates(self):
        flags = [f"FLAG{{deadbeef{index:04x}}}" for index in range(10)]
        messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "task"},
        ]
        for value in flags:
            messages.append({"role": "assistant", "content": "probe"})
            messages.append({"role": "user", "content": "result " + value})

        _, summary = compact_messages(
            messages, max_messages=0, keep_recent=2, summary_chars=4000,
            retained=CTF_RETAINED)
        line = next(line for line in summary.splitlines()
                    if line.startswith("Flag candidates observed:"))
        kept = [value for value in flags if value in line]
        assert len(kept) == 8
        assert flags[-1] not in kept

    def test_weighted_compaction_keeps_a_high_value_old_line(self):
        messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "task"},
            {"role": "user", "content": "old evidence http://10.0.0.7/admin token=SECRET"},
        ]
        for index in range(80):
            messages.append({"role": "assistant", "content": f"low value {index}"})
            messages.append({"role": "user", "content": "x" * 200})

        _, summary = compact_messages(
            messages, max_messages=0, keep_recent=2, summary_chars=1200,
            weights={"http://10.0.0.7/admin": 40, "SECRET": 30})
        assert "http://10.0.0.7/admin" in summary
        assert "SECRET" in summary

    def test_compaction_keeps_more_than_five_flag_candidates(self):
        flags = [f"FLAG{{deadbeef{index:04x}}}" for index in range(7)]
        messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "find the flags"},
        ]
        for index, flag in enumerate(flags):
            messages.append({"role": "user", "content": f"Result: {flag}"})
            messages.append({"role": "assistant", "content": f"next-{index}"})
        messages.extend({"role": "user", "content": f"noise-{index}"}
                        for index in range(10))

        _, summary = compact_messages(messages, max_messages=3, keep_recent=2)

        for flag in flags:
            self.assertIn(flag, summary)

    def test_compaction_keeps_the_newest_lines_of_a_truncated_previous_summary(self):
        old_lines = [f"- user: old-{index} " + "x" * 50 for index in range(60)]
        old_summary = SUMMARY_PREFIX + "\n" + "\n".join(old_lines)
        messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "task"},
            {"role": "user", "content": old_summary},
            {"role": "assistant", "content": "new work"},
            {"role": "user", "content": "recent"},
        ]

        _, summary = compact_messages(messages, max_messages=1, keep_recent=2)

        self.assertIn("old-59 ", summary)
        self.assertNotIn("old-0 ", summary)

    def test_compaction_ignores_flag_search_patterns(self):
        messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "find the flag"},
            {"role": "user", "content": "Result: grep -oE 'FLAG{[^}]+}' page.html"},
        ]
        messages.extend({"role": "assistant" if index % 2 else "user",
                         "content": f"noise-{index}"} for index in range(10))

        _, summary = compact_messages(messages, max_messages=3, keep_recent=2)

        self.assertNotIn("Flag candidates observed", summary)

    def test_compaction_ignores_placeholder_flags(self):
        messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "Result: FLAG{redacted}"},
        ]
        messages.extend({"role": "assistant" if index % 2 else "user",
                         "content": f"noise-{index}"} for index in range(10))

        _, summary = compact_messages(messages, max_messages=3, keep_recent=2)

        self.assertNotIn("Flag candidates observed", summary)


class SkillTests(unittest.TestCase):
    def test_selects_matching_skill_and_falls_back(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "injection").mkdir()
            (root / "injection" / "SKILL.md").write_text("SQL injection workflow", encoding="utf-8")
            (root / "webapp-entry").mkdir()
            (root / "webapp-entry" / "SKILL.md").write_text("Web entry workflow", encoding="utf-8")
            selected = select_skills({"challenge": {"tags": ["sqli"]}}, root)
            fallback = select_skills({"challenge": {"tags": []}}, root)
        self.assertEqual(selected[0][0], "injection")
        self.assertIn("SQL injection", format_skills(selected))
        self.assertEqual(fallback[0][0], "webapp-entry")

    def test_personalise_does_not_select_the_persona_skill(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("osint-persona", "webapp-entry"):
                (root / name).mkdir()
                (root / name / "SKILL.md").write_text(name, encoding="utf-8")
            selected = select_skills(
                {"challenge": {"description": "personalise your profile"}}, root)
            osint = select_skills({"challenge": {"description": "osint on the founder"}}, root)
        self.assertEqual([name for name, _ in selected], ["webapp-entry"])
        self.assertEqual([name for name, _ in osint], ["osint-persona"])


class ToolRegistryTests(unittest.TestCase):
    def test_known_tools_and_metadata(self):
        for name in ("bash", "read_file", "write_file", "browser", "oob",
                     "kb_search", "read_case_dossier", "submit_flag", "record_answer",
                     "mcp", "send_message", "fleet_status"):
            self.assertIn(name, TOOL_SPECS)
        self.assertTrue(TOOL_SPECS["kb_search"].read_only)
        self.assertTrue(TOOL_SPECS["read_file"].parallel_safe)
        self.assertFalse(TOOL_SPECS["bash"].parallel_safe)
        self.assertIn("read-only", format_catalog())

    def test_validation_matches_required_fields_and_special_cases(self):
        self.assertIn("command", validate_tool_call({"tool": "bash"}))
        self.assertIn("timeout", validate_tool_call({"tool": "bash", "command": "id",
                                                     "timeout": 0}))
        self.assertIn("unknown tool", validate_tool_call({"tool": "nope"}))
        self.assertIn("unknown browser action",
                      validate_tool_call({"tool": "browser", "action": "wat"}))
        self.assertIn("category", validate_tool_call({"tool": "kb_search",
                                                      "query": "x", "category": "bad"}))
        self.assertIsNone(validate_tool_call({"tool": "kb_search",
                                              "query": "x", "limit": "3"}))
        self.assertIn("limit", validate_tool_call({"tool": "kb_search",
                                                   "query": "x", "limit": "many"}))
        self.assertIn("needs flag/answer",
                      validate_tool_call({"tool": "submit_flag"}))
        self.assertIn("arguments", validate_tool_call({"tool": "mcp", "name": "get_me",
                                                        "arguments": 5}))
        self.assertIsNone(validate_tool_call({"tool": "mcp", "name": "get_me",
                                              "arguments": "{}"}))
        self.assertIsNone(validate_tool_call({"tool": "mcp", "name": "get_me",
                                              "arguments": {}}))
        self.assertIn("to", validate_tool_call({"tool": "send_message",
                                                "text": "hi"}))
        self.assertIsNone(validate_tool_call({"tool": "send_message",
                                              "to": "router", "text": "hi"}))
        self.assertIsNone(validate_tool_call({"tool": "fleet_status"}))
        self.assertIsNone(validate_tool_call({"tool": "read_file", "path": "a"}))
        self.assertIsNone(validate_tool_call({"tool": "submit_flag",
                                              "question_id": "technique",
                                              "answer": ["ssrf", "lfi"]}))

        self.assertIn("expected_sha256", validate_tool_call({
            "tool": "write_file", "path": "a", "content": "new"}))
        self.assertIn("'missing'", validate_tool_call({
            "tool": "write_file", "path": "a", "content": "new",
            "expected_sha256": None}))
        self.assertIsNone(validate_tool_call({"tool": "write_file", "path": "a",
                                              "content": "new", "expected_sha256": "missing"}))
        self.assertIn("expected_sha256", validate_tool_call({
            "tool": "write_file", "path": "a", "content": "new",
            "expected_sha256": "not-a-version"}))

    def test_validation_rejects_arguments_outside_tool_schema(self):
        error = validate_tool_call({"tool": "read_file", "path": "a", "command": "id"})
        self.assertIn("unexpected argument", error)
        self.assertIsNone(validate_tool_call({"tool": "browser", "action": "text"}))
        self.assertIsNone(validate_tool_call({
            "tool": "bash", "command": "id", "label": "recon"}))
        self.assertIsNone(validate_tool_call({
            "tool": "bash_batch",
            "commands": json.dumps([{"command": "id", "label": "one"}])}))
        self.assertIsNone(validate_tool_call({
            "tool": "read_files", "paths": json.dumps(["a.txt"])}))


class VerifierTests(unittest.TestCase):
    def test_placeholder_flags_are_rejected(self):
        for value in ("FLAG{flag}", "CTF{test}", "flag{xxxx}", "FLAG{your_flag}"):
            with self.subTest(value=value):
                self.assertTrue(is_placeholder_flag(value))
        self.assertFalse(is_placeholder_flag("FLAG{local_agent_works_2026}"))

    def test_hackthebox_flags_are_candidates(self):
        values = list(iter_flag_candidates(
            "leaked HTB{n33dl3_1n_a_l00t_stack} and FLAG{ok_value}"))
        self.assertEqual(values, ["HTB{n33dl3_1n_a_l00t_stack}",
                                  "FLAG{ok_value}"])
        values = list(iter_flag_candidates(
            "HTB{truncated_decoy_without_close\nHTB{real_value}"))
        self.assertEqual(values, ["HTB{real_value}"])

    def test_answer_error_checks_choices_and_placeholder(self):
        task = {"questions": [{"id": "q1", "choices": ["a", "b"]},
                              {"id": "flag", "prompt": "flag"}]}
        self.assertIn("expects one of", answer_error(task, "q1", "c"))
        self.assertIsNone(answer_error(task, "q1", "a"))
        self.assertIn("placeholder", answer_error(
            task, "flag", "FLAG{flag}",
            placeholder_check=is_placeholder_flag))
        self.assertIn("not in the task", answer_error(task, "other", "x"))

    def test_answer_error_accepts_whole_task_answers_when_questions_are_absent(self):
        # TSecBench 列表接口不返回 questions：答案按整题提交，不应被
        # question_id 绑定校验拦掉，但空值与占位 flag 仍要拒。
        for task in ({}, {"questions": []}, {"questions": None},
                     {"questions": ["oops"]}):
            with self.subTest(task=task):
                self.assertIsNone(answer_error(task, "flag", "flag{real_value}"))
                self.assertEqual(answer_error(task, "flag", "  "),
                                 "Error: answer must be non-empty text")
                self.assertIn("placeholder", answer_error(
                    task, "flag", "FLAG{flag}",
                    placeholder_check=is_placeholder_flag))

    def test_multi_select_answers_accept_lists_and_normalize_choice_names(self):
        task = {"questions": [{"id": "technique", "mode": "multi_select",
                               "choices": ["ssrf", "lfi", "xss"]}]}
        self.assertIsNone(answer_error(task, "technique", ["ssrf", "lfi"]))
        self.assertIsNone(answer_error(task, "technique", "ssrf,lfi"))
        self.assertIsNone(answer_error(task, "technique", '["ssrf", "lfi"]'))
        self.assertIn("unknown", answer_error(task, "technique", ["ssrf", "nope"]))
        self.assertIn("non-empty", answer_error(task, "technique", []))
        self.assertEqual(normalize_answer(task, "technique", '["SSRF", "lfi"]'),
                         ["ssrf", "lfi"])

    def test_submission_value_accepts_aliases_and_normalizes_items(self):
        self.assertEqual(submission_value({"answer": "a01"}), "a01")
        self.assertEqual(submission_value({"flag": "  FLAG{x}  "}), "FLAG{x}")
        self.assertEqual(submission_value({"answer": ["ssrf", " lfi ", ""]}),
                         ["ssrf", "lfi"])
        self.assertEqual(submission_value({"text": "free text"}), "free text")
        self.assertEqual(submission_value({"value": None}), "")
        self.assertEqual(submission_value({}), "")
        self.assertEqual(submission_value(None), "")

    def test_receipt_is_correct_requires_a_boolean_or_status(self):
        self.assertTrue(receipt_is_correct({"correct": True}))
        self.assertTrue(receipt_is_correct({"status": "already_solved"}))
        self.assertFalse(receipt_is_correct({"correct": "true"}))
        self.assertFalse(receipt_is_correct(None))


class VerifierImplementationTests(unittest.TestCase):
    def test_local_verifier_accepts_and_rejects_the_declared_answer(self):
        task = {"questions": [{"id": "flag", "expected_answer": "FLAG{local}"}]}
        verifier = LocalVerifier(task)
        accepted = verifier.verify("flag", "  FLAG{local} ")
        self.assertEqual(accepted.status, "accepted")
        self.assertEqual(accepted.authority, "automated_check")
        self.assertEqual(accepted.evidence_refs, ("local-expected:flag",))
        rejected = verifier.verify("flag", "FLAG{other}")
        self.assertEqual(rejected.status, "rejected")
        self.assertIn("does not match", rejected.reason)

    def test_local_verifier_reads_a_work_dir_expected_file(self):
        task = {"questions": [{"id": "flag", "prompt": "flag"}]}
        with tempfile.TemporaryDirectory() as work:
            (Path(work) / "expected.txt").write_text("FLAG{from_file}\n",
                                                     encoding="utf-8")
            verifier = LocalVerifier(task, work_dir=work)
            self.assertEqual(verifier.verify("flag", "FLAG{from_file}").status,
                             "accepted")
            missing = LocalVerifier(task).verify("flag", "FLAG{from_file}")
        self.assertEqual(missing.status, "not_evaluated")
        self.assertIn("no local expected answer", missing.reason)

    def test_expected_file_only_applies_to_the_first_of_several_questions(self):
        task = {"questions": [{"id": "one"}, {"id": "two"}]}
        with tempfile.TemporaryDirectory() as work:
            (Path(work) / "expected.txt").write_text("FLAG{only_first}\n",
                                                     encoding="utf-8")
            verifier = LocalVerifier(task, work_dir=work)
            self.assertEqual(verifier.verify("one", "FLAG{only_first}").status,
                             "accepted")
            self.assertEqual(verifier.verify("two", "FLAG{only_first}").status,
                             "not_evaluated")

    def test_local_verifier_compares_multi_select_as_a_set(self):
        task = {"questions": [{"id": "technique", "mode": "multi_select",
                               "choices": ["ssrf", "lfi"],
                               "expected_answer": ["ssrf", "lfi"]}]}
        verifier = LocalVerifier(task)
        self.assertEqual(verifier.verify("technique", ["lfi", "ssrf"]).status,
                         "accepted")
        self.assertEqual(verifier.verify("technique", ["ssrf"]).status,
                         "rejected")

    def test_reproduction_verifier_uses_explicit_timeout_encoding_and_cwd(self):
        task = {"questions": [{"id": "proof", "reproduce": {
            "command": "python exp.py", "expected_output": "proof\n"}}]}
        calls = []

        def runner(command, *, cwd, timeout, encoding):
            calls.append((command, cwd, timeout, encoding))
            return SimpleNamespace(returncode=0, stdout="proof\r\n")

        with tempfile.TemporaryDirectory() as work:
            verifier = ReproductionVerifier(task, runner=runner, work_dir=work,
                                            timeout=12, encoding="gbk")
            accepted = verifier.verify("proof", "unused")
            self.assertEqual(accepted.status, "accepted")
            self.assertEqual(accepted.evidence_refs, ("reproduction:proof",))
            self.assertEqual(calls[0][1], work)
            self.assertEqual(calls[0][2], 12.0)
            self.assertEqual(calls[0][3], "gbk")

    def test_reproduction_verifier_reports_timeout_and_bad_exit(self):
        task = {"questions": [{"id": "proof", "reproduce": {
            "command": "python exp.py", "expected_output": "proof"}}]}

        def timing_out(_command, **_kwargs):
            raise TimeoutError("boom")

        timeout_decision = ReproductionVerifier(task, runner=timing_out).verify(
            "proof", "unused")
        self.assertEqual(timeout_decision.status, "needs_review")
        self.assertIn("timed out", timeout_decision.reason)

        bad = ReproductionVerifier(
            task, runner=lambda _command, **_kwargs: SimpleNamespace(
                returncode=3, stdout="")).verify("proof", "unused")
        self.assertEqual(bad.status, "rejected")
        self.assertIn("code 3", bad.reason)

    def test_selection_requires_an_explicit_platform_or_local_choice(self):
        platform_task = {"questions": [{"id": "flag"}],
                         "require_platform_receipt": True}
        verifier, reason = select_verifier(platform_task, platform_available=False)
        self.assertIsNone(verifier)
        self.assertIn("platform receipt is required", reason)

        marker = object()
        verifier, reason = select_verifier(
            platform_task, platform_available=True,
            platform_factory=lambda _task: marker)
        self.assertEqual(verifier, marker)
        self.assertEqual(reason, "")

        local_task = {"questions": [{"id": "flag", "expected_answer": "FLAG{x}"}]}
        verifier, reason = select_verifier(local_task, platform_available=True)
        self.assertIsInstance(verifier, LocalVerifier)
        self.assertEqual(reason, "")

        unknown = {"questions": [], "verifier": "magic"}
        verifier, reason = select_verifier(unknown, platform_available=False)
        self.assertIsNone(verifier)
        self.assertIn("unknown verifier kind", reason)

        verifier, reason = select_verifier({"questions": [], "verifier": "local"},
                                           platform_available=True)
        self.assertIsNone(verifier)
        self.assertIn("no local expected answer", reason)

    def test_decision_maps_onto_the_domain_outcome_contract(self):
        decision = VerifierDecision("accepted", evidence_refs=("local:flag",))
        outcome = decision.to_outcome("ctf", "TASK-1")
        self.assertIsInstance(outcome, DomainOutcome)
        self.assertEqual(outcome.status, "accepted")
        self.assertEqual(outcome.authority, "automated_check")
        self.assertEqual(outcome.evidence_refs, ("local:flag",))
        with self.assertRaises(ProtocolError):
            VerifierDecision("accepted").to_outcome("ctf", "TASK-1")


class PlannerTests(unittest.TestCase):
    def test_hints_follow_tags(self):
        self.assertIn("exceptional-condition", weakness_hint({
            "challenge": {"tags": ["mishandling_exceptional_conditions"],
                          "description": "graceful degradation with debug info"}}))
        self.assertIn("authorization", weakness_hint({
            "challenge": {"tags": ["idor"], "description": "object access"}}))
        self.assertIn("template", weakness_hint({
            "challenge": {"tags": ["ssti"], "description": "render"}}))
        self.assertIn("server-side URL", weakness_hint({
            "challenge": {"tags": ["ssrf"], "description": "fetch a URL"}}))
        self.assertIn("path handling", weakness_hint({
            "challenge": {"tags": [], "description": "read attachments/flag.txt"}}))
        self.assertIn("advertised entry point", weakness_hint({
            "challenge": {"tags": [], "description": "unknown"}}))

    def test_initial_plan_has_the_expected_steps(self):
        plan = initial_plan({"challenge": {"name": "Demo", "tags": ["jwt"]}})
        self.assertEqual([step.id for step in plan],
                         ["recon", "probe", "verify", "submit"])
        self.assertIn("token validation", plan[1].goal)
        self.assertIn("0000", plan[1].goal)
        self.assertIn("1. [pending]", format_plan(plan))

    def test_replan_triggers_on_stagnation_not_twice_in_a_row(self):
        state = RuntimeState(turn=4, last_progress_turn=0, last_replan_turn=-1)
        self.assertTrue(should_replan(state, 4))
        state.last_replan_turn = 4
        self.assertFalse(should_replan(state, 5))
        self.assertTrue(should_replan(state, 7))

    def test_replan_stops_after_three_planner_calls(self):
        state = RuntimeState(turn=30, last_progress_turn=0, last_replan_turn=25,
                             replan_count=3)
        self.assertFalse(should_replan(state, 30))

    def test_late_turn_with_recent_progress_does_not_replan(self):
        state = RuntimeState(turn=30, last_progress_turn=29, last_replan_turn=25)
        self.assertFalse(should_replan(state, 30))

    def test_replan_triggers_after_repeated_failures(self):
        state = RuntimeState(turn=5, last_progress_turn=5, last_replan_turn=-1)
        state.failures = ["a", "b", "c"]
        self.assertTrue(should_replan(state, 5))


if __name__ == "__main__":
    unittest.main()
