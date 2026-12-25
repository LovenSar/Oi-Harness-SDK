from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "harness" / "tools"))
import local_chat
from oi_core.contracts import DomainOutcome, RunResult, RunStatus, ToolCall, ToolResult
from oi_core.storage import RuntimeStoreError, SQLiteRuntimeStore
from local_chat_fakes import FakeAgent


class LocalChatDomainTests(unittest.TestCase):
    @staticmethod
    def _programming_outcome(calls, results, commands=("check",),
                              run_status=RunStatus.COMPLETED):
        result = RunResult(run_status, [], 1, tuple(calls), tuple(results),
                           run_id="programming-run-x")
        event = local_chat.programming_outcome_event(result, verification_commands=commands)
        return DomainOutcome.from_dict(event["payload"]["outcome"])

    def test_programming_acceptance_requires_every_configured_check(self):
        write = ToolCall("w1", "write_file", {
            "path": "src/app.py", "content": "print(1)\n", "expected_sha256": "missing",
        })
        first = ToolCall("b1", "bash", {"command": "check-a"})
        second = ToolCall("b2", "bash", {"command": "check-b"})

        only_one = self._programming_outcome(
            [write, first],
            [ToolResult("w1", "write_file", "wrote", "completed"),
             ToolResult("b1", "bash", "ok", "completed")],
            commands=("check-a", "check-b"),
        )
        self.assertEqual(only_one.status, "not_evaluated")

        both = self._programming_outcome(
            [write, first, second],
            [ToolResult("w1", "write_file", "wrote", "completed"),
             ToolResult("b1", "bash", "ok", "completed"),
             ToolResult("b2", "bash", "ok", "completed")],
            commands=("check-a", "check-b"),
        )
        self.assertEqual(both.status, "accepted")

    def test_programming_acceptance_requires_checks_after_the_last_change(self):
        write = ToolCall("w1", "write_file", {
            "path": "src/app.py", "content": "print(1)\n", "expected_sha256": "missing",
        })
        check = ToolCall("b1", "bash", {"command": "check-a"})

        before = self._programming_outcome(
            [check, write],
            [ToolResult("b1", "bash", "ok", "completed"),
             ToolResult("w1", "write_file", "wrote", "completed")],
            commands=("check-a",),
        )
        self.assertEqual(before.status, "not_evaluated")

        after = self._programming_outcome(
            [write, check],
            [ToolResult("w1", "write_file", "wrote", "completed"),
             ToolResult("b1", "bash", "ok", "completed")],
            commands=("check-a",),
        )
        self.assertEqual(after.status, "accepted")

    def test_programming_acceptance_rejects_a_failed_check(self):
        write = ToolCall("w1", "write_file", {
            "path": "src/app.py", "content": "print(1)\n", "expected_sha256": "missing",
        })
        check = ToolCall("b1", "bash", {"command": "check-a"})

        failed = self._programming_outcome(
            [write, check],
            [ToolResult("w1", "write_file", "wrote", "completed"),
             ToolResult("b1", "bash", "boom\n[exit 1]", "completed", exit_code=1)],
            commands=("check-a",),
        )
        self.assertEqual(failed.status, "rejected")

    def test_programming_outcome_rejects_failed_verification_with_zero_exit_code(self):
        calls = [
            ToolCall("w1", "write_file", {
                "path": "src/app.py",
                "content": "print(1)\n",
                "expected_sha256": "missing",
            }),
            ToolCall("b1", "bash", {"command": "check-a"}),
            ToolCall("b2", "bash", {"command": "check-b"}),
        ]
        results_prefix = [
            ToolResult("w1", "write_file", "wrote", "completed"),
            ToolResult("b1", "bash", "ok", "completed", exit_code=0),
        ]
        failed_results = (
            ("explicit zero", ToolResult("b2", "bash", "check failed", "failed", exit_code=0)),
            ("parsed zero", ToolResult("b2", "bash", "check failed\n[exit 0]", "failed")),
        )

        for label, failed_result in failed_results:
            with self.subTest(result=label):
                outcome = self._programming_outcome(
                    calls,
                    [*results_prefix, failed_result],
                    commands=("check-a", "check-b"),
                )
                self.assertEqual(outcome.status, "rejected")
                self.assertEqual(outcome.authority, "automated_check")
                self.assertEqual(
                    outcome.reason,
                    "验证命令状态为 failed，退出码为 0 也不能验收。",
                )
                digest = hashlib.sha256(failed_result.output.encode("utf-8")).hexdigest()
                self.assertIn(f"verify:b2:exit=0:sha256={digest}", outcome.evidence_refs)

    def test_programming_outcome_uses_last_result_for_retried_command(self):
        calls = [
            ToolCall("w1", "write_file", {
                "path": "src/app.py",
                "content": "print(1)\n",
                "expected_sha256": "missing",
            }),
            ToolCall("b1", "bash", {"command": "check"}),
            ToolCall("b2", "bash", {"command": "check"}),
        ]
        write_result = ToolResult("w1", "write_file", "wrote", "completed")

        accepted = self._programming_outcome(
            calls,
            [
                write_result,
                ToolResult("b1", "bash", "failed", "failed", exit_code=0),
                ToolResult("b2", "bash", "ok", "completed", exit_code=0),
            ],
            commands=("check",),
        )
        rejected = self._programming_outcome(
            calls,
            [
                write_result,
                ToolResult("b1", "bash", "ok", "completed", exit_code=0),
                ToolResult("b2", "bash", "failed", "failed", exit_code=0),
            ],
            commands=("check",),
        )

        self.assertEqual(accepted.status, "accepted")
        self.assertEqual(accepted.authority, "automated_check")
        self.assertTrue(accepted.evidence_refs)
        self.assertEqual(rejected.status, "rejected")
        self.assertEqual(rejected.authority, "automated_check")
        self.assertTrue(rejected.evidence_refs)

    def test_programming_evidence_rejects_ambiguous_receipts(self):
        write = ToolCall("w1", "write_file", {
            "path": "src/app.py", "content": "print(1)\n",
            "expected_sha256": "missing",
        })
        write_result = ToolResult("w1", "write_file", "wrote", "completed")
        check = ToolCall("b1", "bash", {"command": "check"})
        check_result = ToolResult("b1", "bash", "ok", "completed", exit_code=0)

        shared_write = ToolCall("shared", "write_file", {
            "path": "src/app.py", "content": "print(1)\n",
            "expected_sha256": "missing",
        })
        shared_check = ToolCall("shared", "bash", {"command": "check"})
        cases = (
            (
                "wrong result name",
                [write, check],
                [write_result, ToolResult("b1", "write_file", "ok", "completed")],
                True,
                False,
            ),
            (
                "duplicate result",
                [write, check],
                [write_result, check_result, check_result],
                True,
                False,
            ),
            (
                "duplicate call ID reuses one result",
                [shared_write, shared_check],
                [ToolResult("shared", "write_file", "wrote", "completed")],
                False,
                False,
            ),
        )

        for label, calls, results, want_write_ref, want_verify_ref in cases:
            with self.subTest(case=label):
                outcome = self._programming_outcome(calls, results)
                self.assertEqual(outcome.status, "not_evaluated")
                self.assertEqual(outcome.authority, "domain_controller")
                self.assertEqual(
                    any(ref.startswith("write:") for ref in outcome.evidence_refs),
                    want_write_ref,
                )
                self.assertEqual(
                    any(ref.startswith("verify:") for ref in outcome.evidence_refs),
                    want_verify_ref,
                )

        retry = ToolCall("b2", "bash", {"command": "check"})
        retry_calls = [write, check, retry]
        earlier_success = ToolResult("b1", "bash", "old success", "completed", exit_code=0)
        latest_cases = (
            ("missing receipt", None),
            ("wrong result name", ToolResult("b2", "write_file", "wrong", "completed")),
        )
        for label, latest_result in latest_cases:
            with self.subTest(case=label):
                results = [write_result, earlier_success]
                if latest_result is not None:
                    results.append(latest_result)
                outcome = self._programming_outcome(retry_calls, results)
                self.assertEqual(outcome.status, "not_evaluated")
                self.assertEqual(outcome.authority, "domain_controller")
                self.assertFalse(
                    any(ref.startswith("verify:") for ref in outcome.evidence_refs)
                )

        latest_result = ToolResult("b2", "bash", "latest check", "completed", exit_code=0)
        latest_ref = (
            "verify:b2:exit=0:sha256="
            + hashlib.sha256(latest_result.output.encode("utf-8")).hexdigest()
        )
        anomaly_cases = (
            (
                "early wrong name",
                [ToolResult("b1", "write_file", "wrong", "completed")],
            ),
            (
                "early duplicate result",
                [
                    check_result,
                    ToolResult("b1", "bash", "duplicate", "completed", exit_code=0),
                ],
            ),
        )
        for label, anomalous_results in anomaly_cases:
            with self.subTest(case=label):
                outcome = self._programming_outcome(
                    [write, check, retry],
                    [write_result, *anomalous_results, latest_result],
                )
                self.assertEqual(outcome.status, "accepted")
                self.assertEqual(outcome.authority, "automated_check")
                verify_refs = [
                    ref for ref in outcome.evidence_refs if ref.startswith("verify:")
                ]
                self.assertEqual(verify_refs, [latest_ref])

    def test_programming_evidence_tracks_unconfirmed_writes(self):
        write = ToolCall("w1", "write_file", {
            "path": "src/app.py", "content": "print(1)\n",
            "expected_sha256": "missing",
        })
        write_result = ToolResult("w1", "write_file", "wrote", "completed")
        check = ToolCall("b1", "bash", {"command": "check"})
        check_result = ToolResult("b1", "bash", "ok", "completed", exit_code=0)

        wrong_name_write = self._programming_outcome(
            [write, check],
            [ToolResult("w1", "bash", "wrong name", "completed"), check_result],
        )
        self.assertEqual(wrong_name_write.status, "not_evaluated")
        self.assertEqual(wrong_name_write.authority, "domain_controller")
        self.assertFalse(
            any(ref.startswith("write:") for ref in wrong_name_write.evidence_refs)
        )

        late_write = ToolCall("w2", "write_file", {
            "path": "src/final.py", "content": "print(2)\n",
            "expected_sha256": "missing",
        })
        uncertain_results = (
            ("missing receipt", None),
            ("wrong result name", ToolResult("w2", "bash", "wrong name", "completed")),
        )
        for label, late_result in uncertain_results:
            with self.subTest(case=label):
                results = [write_result, check_result]
                if late_result is not None:
                    results.append(late_result)
                outcome = self._programming_outcome([write, check, late_write], results)
                self.assertEqual(outcome.status, "not_evaluated")
                self.assertEqual(outcome.authority, "domain_controller")
                self.assertEqual(
                    outcome.reason,
                    "验证命令早于可能的文件改动，无法确认覆盖最终状态：check",
                )

        ambiguous_write = ToolCall("w0", "write_file", {
            "path": "src/early.py", "content": "print(0)\n",
            "expected_sha256": "missing",
        })
        confirmed_write = ToolCall("w3", "write_file", {
            "path": "src/final.py", "content": "print(3)\n",
            "expected_sha256": "missing",
        })
        recovered = self._programming_outcome(
            [ambiguous_write, confirmed_write, check],
            [
                ToolResult("w0", "bash", "wrong name", "completed"),
                ToolResult("w3", "write_file", "wrote", "completed"),
                check_result,
            ],
        )
        self.assertEqual(recovered.status, "accepted")
        self.assertEqual(recovered.authority, "automated_check")
        self.assertTrue(
            any(ref.startswith("write:src/final.py:") for ref in recovered.evidence_refs)
        )
        self.assertFalse(
            any(ref.startswith("write:src/early.py:") for ref in recovered.evidence_refs)
        )

    def test_programming_evidence_ignores_unrelated_ids_and_prioritizes_unknown_effects(self):
        write = ToolCall("w1", "write_file", {
            "path": "src/app.py", "content": "print(1)\n",
            "expected_sha256": "missing",
        })
        check = ToolCall("b1", "bash", {"command": "check"})
        noise_a = ToolCall("noise", "read_file", {"path": "src/noise.py"})
        noise_b = ToolCall("noise", "read_file", {"path": "src/noise.py"})
        missing = ToolCall("missing", "read_file", {"path": "src/missing.py"})
        unrelated = self._programming_outcome(
            [write, check, noise_a, noise_b, missing],
            [
                ToolResult("w1", "write_file", "wrote", "completed"),
                ToolResult("b1", "bash", "ok", "completed", exit_code=0),
                ToolResult("noise", "read_file", "failed", "failed"),
                ToolResult("noise", "read_file", "not started", "not_started"),
            ],
        )
        self.assertEqual(unrelated.status, "accepted")
        self.assertEqual(unrelated.authority, "automated_check")

        unknown = self._programming_outcome(
            [write, check, ToolCall("side", "read_file", {"path": "src/side.py"})],
            [
                ToolResult("w1", "write_file", "wrote", "completed"),
                ToolResult("b1", "bash", "ok", "completed", exit_code=0),
                ToolResult(
                    "side", "read_file", "uncertain", "failed",
                    side_effect_unknown=True,
                ),
            ],
        )
        self.assertEqual(unknown.status, "needs_reconciliation")
        self.assertEqual(unknown.authority, "domain_controller")
        self.assertEqual(
            unknown.reason,
            "工具副作用结果未确定，需要核对后才能继续。",
        )

    def test_programming_acceptance_rejects_a_cancelled_run(self):
        write = ToolCall("w1", "write_file", {
            "path": "src/app.py", "content": "print(1)\n", "expected_sha256": "missing",
        })
        check = ToolCall("b1", "bash", {"command": "check-a"})

        cancelled = self._programming_outcome(
            [write, check],
            [ToolResult("w1", "write_file", "wrote", "completed"),
             ToolResult("b1", "bash", "ok", "completed")],
            run_status=RunStatus.CANCELLED,
        )
        self.assertEqual(cancelled.status, "not_evaluated")

    def test_programming_acceptance_rejects_an_undecidable_check(self):
        write = ToolCall("w1", "write_file", {
            "path": "src/app.py", "content": "print(1)\n", "expected_sha256": "missing",
        })
        check = ToolCall("b1", "bash", {"command": "check-a"})

        timed_out = self._programming_outcome(
            [write, check],
            [ToolResult("w1", "write_file", "wrote", "completed"),
             ToolResult("b1", "bash", "partial output\n[TIMEOUT 60s]", "completed")],
            commands=("check-a",),
        )
        self.assertEqual(timed_out.status, "rejected")

        not_started = self._programming_outcome(
            [write, check],
            [ToolResult("w1", "write_file", "wrote", "completed"),
             ToolResult("b1", "bash", "Error: [not started] boom", "not_started")],
            commands=("check-a",),
        )
        self.assertEqual(not_started.status, "not_evaluated")

    def test_programming_run_keeps_model_success_claim_unassessed(self):
        class ClaimingAgent(FakeAgent):
            def llm(self, messages):
                self.seen.append(json.dumps(messages, ensure_ascii=False))
                return "All requested tests passed; the task is complete.", None

        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            store = SQLiteRuntimeStore(work / "runtime.sqlite3")
            try:
                chat = local_chat.Chat(ClaimingAgent(), work, None, store=store,
                                       domain="programming")
                chat.run_turn("Fix the program and verify it.")

                run = store.list_runs(chat.session_id)[0]
                events = store.list_domain_events("programming", run["run_id"])
                duplicate = store.record_domain_event(
                    domain=events[0]["domain"], domain_run_id=events[0]["domain_run_id"],
                    source_event_id=events[0]["source_event_id"], kind=events[0]["kind"],
                    source_sha256=events[0]["source_sha256"], payload=events[0]["payload"],
                )
            finally:
                store.close()

        self.assertEqual(run["status"], "completed")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0], duplicate)
        outcome = DomainOutcome.from_dict(events[0]["payload"]["outcome"])
        self.assertEqual(outcome.status, "not_evaluated")
        self.assertEqual(outcome.authority, "domain_controller")

    def test_programming_outcome_requires_reconciliation_for_unknown_effects(self):
        result = RunResult(
            status=RunStatus.CANCELLED,
            messages=[],
            turns=1,
            tool_calls=(ToolCall(id="call-1", name="bash", arguments={"command": "deploy"}),),
            tool_results=(ToolResult(call_id="call-1", name="bash", output="",
                                     status="unknown", side_effect_unknown=True),),
            run_id="programming-run-1",
        )

        event = local_chat.programming_outcome_event(result)
        outcome = DomainOutcome.from_dict(event["payload"]["outcome"])

        self.assertEqual(outcome.status, "needs_reconciliation")
        self.assertIn("tool-call:call-1", outcome.evidence_refs)

    def test_programming_acceptance_uses_writes_and_configured_verification_only(self):
        content = "print(1)\n"
        after = hashlib.sha256(content.encode("utf-8")).hexdigest()
        write = ToolCall("w1", "write_file", {
            "path": "src/app.py", "content": content, "expected_sha256": "missing",
        })
        verify = ToolCall("b1", "bash", {"command": "python -m unittest"})
        other = ToolCall("b2", "bash", {"command": "echo tests passed"})
        base = dict(messages=[], turns=1, run_id="programming-run-2",
                    status=RunStatus.COMPLETED)

        accepted = local_chat.programming_outcome_event(RunResult(
            tool_calls=(write, verify),
            tool_results=(
                ToolResult("w1", "write_file", "wrote", "completed"),
                ToolResult("b1", "bash", "ok", "completed"),
            ), **base,
        ), verification_commands=("python -m unittest",))
        accepted_outcome = DomainOutcome.from_dict(accepted["payload"]["outcome"])
        self.assertEqual(accepted_outcome.status, "accepted")
        self.assertEqual(accepted_outcome.authority, "automated_check")
        self.assertIn(f"write:src/app.py:missing:{after}", accepted_outcome.evidence_refs)
        self.assertTrue(any(ref.startswith("verify:b1:exit=0:")
                            for ref in accepted_outcome.evidence_refs))

        claimed = local_chat.programming_outcome_event(RunResult(
            tool_calls=(write, other),
            tool_results=(
                ToolResult("w1", "write_file", "wrote", "completed"),
                ToolResult("b2", "bash", "All requested tests passed", "completed"),
            ), **base,
        ), verification_commands=("python -m unittest",))
        self.assertEqual(DomainOutcome.from_dict(
            claimed["payload"]["outcome"]).status, "not_evaluated")

        failed = local_chat.programming_outcome_event(RunResult(
            tool_calls=(write, verify),
            tool_results=(
                ToolResult("w1", "write_file", "wrote", "completed"),
                ToolResult("b1", "bash", "boom\n[exit 1]", "completed"),
            ), **base,
        ), verification_commands=("python -m unittest",))
        self.assertEqual(DomainOutcome.from_dict(failed["payload"]["outcome"]).status,
                         "rejected")

    def test_read_file_rejects_paths_outside_the_session_workspace(self):
        class TrackingAgent(FakeAgent):
            read_path = None

            def read_file(self, path, **_kwargs):
                self.read_path = path
                return Path(path).read_text(encoding="utf-8")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            work = root / "work"
            work.mkdir()
            outside = root / "private.txt"
            outside.write_text("private", encoding="utf-8")
            agent = TrackingAgent()
            chat = local_chat.Chat(agent, work, None, domain="programming")

            result = chat.execute({"tool": "read_file", "path": str(outside)})

        self.assertIn("outside the workspace", result)
        self.assertIsNone(agent.read_path)

    def test_programming_domain_binds_a_programming_session_and_hides_ctf_tools(self):
        with tempfile.TemporaryDirectory() as temporary:
            work = Path(temporary)
            store = SQLiteRuntimeStore(work / "runtime.sqlite3")
            try:
                chat = local_chat.Chat(FakeAgent(), work, None, store=store,
                                       domain="programming")

                self.assertEqual(chat.domain, "programming")
                self.assertEqual(set(chat.tool_specs), {
                    "bash", "read_file", "write_file", "subagent",
                    "subagent_start", "subagent_result", "subagent_cancel",
                })
                self.assertIn("relevant tests or build", chat.messages[0]["content"].lower())
                self.assertNotIn('"tool":"submit_flag"', chat.messages[0]["content"])
                self.assertNotIn("mcp", chat.tool_help)
                self.assertEqual(store.get_session(chat.session_id)["metadata"][
                    "runtime_spec"]["domain"], "programming")
                self.assertIn("unknown tool", chat.execute({
                    "tool": "submit_flag", "question_id": "q1", "flag": "FLAG{blocked}",
                }))
                self.assertEqual(chat.answers, {})
                with self.assertRaisesRegex(ValueError, "cannot load a CTF task"):
                    local_chat.Chat(FakeAgent(), work, {"challenge": {}},
                                    domain="programming")
                with self.assertRaisesRegex(RuntimeStoreError, "does not accept CTF task"):
                    chat.load_task(work / "task.json")
            finally:
                store.close()

    def test_programming_domain_refuses_ctf_tool_calls_before_dispatch(self):
        class CTFToolAgent(FakeAgent):
            def llm(self, messages):
                self.seen.append(json.dumps(messages, ensure_ascii=False))
                if len(self.seen) == 1:
                    return ('{"tool":"submit_flag","question_id":"q1",'
                            '"flag":"FLAG{blocked}"}', None)
                return "The CTF tool was not run.", None

            def parse_tool_calls(self, reply):
                try:
                    call = json.loads(reply)
                except ValueError:
                    return []
                return [call] if isinstance(call, dict) and call.get("tool") else []

        agent = CTFToolAgent()
        chat = local_chat.Chat(agent, Path("."), None, domain="programming")

        chat.run_turn("Do not submit anything; inspect the code only.")

        self.assertEqual(chat.answers, {})
        self.assertFalse(chat._reconciliation_only)
        self.assertIn("unknown tool 'submit_flag'", agent.seen[1])

    def test_programming_evidence_cap_preserves_decisive_references(self):
        def run_case(write_count, outputs=("ok", "ok"), *, failed=False,
                     unknown=False, run_id="programming-cap"):
            writes = [
                ToolCall(f"w{i}", "write_file", {
                    "path": f"src/{i}.py", "content": f"print({i})\n",
                    "expected_sha256": "missing",
                })
                for i in range(write_count)
            ]
            checks = [
                ToolCall(f"b{i}", "bash", {"command": f"check-{i}"})
                for i in range(len(outputs))
            ]
            calls = [*writes, *checks]
            results = [
                ToolResult(call.id, call.name, "wrote", "completed")
                for call in writes
            ]
            results.extend(
                ToolResult(
                    call.id, call.name, output, "completed",
                    exit_code=(None if "TIMEOUT" in output else
                               1 if failed and i == len(outputs) - 1 else 0),
                )
                for i, (call, output) in enumerate(zip(checks, outputs))
            )
            if unknown:
                calls.append(ToolCall("u0", "read_file", {"path": "src/unknown.py"}))
                results.append(ToolResult(
                    "u0", "read_file", "uncertain", "failed",
                    side_effect_unknown=True,
                ))
            event = local_chat.programming_outcome_event(
                RunResult(
                    RunStatus.COMPLETED, [], 1, tuple(calls), tuple(results),
                    run_id=run_id,
                ),
                verification_commands=tuple(f"check-{i}" for i in range(len(outputs))),
            )
            return event, DomainOutcome.from_dict(event["payload"]["outcome"])

        exact_event, exact = run_case(61)
        self.assertEqual(len(exact.evidence_refs), 64)
        self.assertEqual(
            exact.evidence_refs,
            tuple(exact_event["payload"]["outcome"]["evidence_refs"]),
        )
        self.assertTrue(exact.evidence_refs[-1].startswith("verify:b1:"))

        _, two_checks = run_case(62)
        self.assertEqual(len(two_checks.evidence_refs), 64)
        self.assertTrue(any(ref.startswith("verify:b0:")
                            for ref in two_checks.evidence_refs))
        self.assertTrue(any(ref.startswith("verify:b1:")
                            for ref in two_checks.evidence_refs))
        self.assertTrue(any(ref.startswith("write:src/61.py:")
                            for ref in two_checks.evidence_refs))

        first_event, first = run_case(63, ("same", "ok"), run_id="programming-hash")
        second_event, second = run_case(63, ("changed", "ok"), run_id="programming-hash")
        self.assertNotEqual(first_event["source_sha256"], second_event["source_sha256"])
        self.assertTrue(any(ref.startswith("verify:b0:") for ref in first.evidence_refs))
        self.assertTrue(any(ref.startswith("verify:b0:") for ref in second.evidence_refs))

        _, failed_tail = run_case(65, ("ok",), failed=True)
        self.assertEqual(failed_tail.status, "rejected")
        self.assertTrue(any(ref.startswith("verify:b0:exit=1:")
                            for ref in failed_tail.evidence_refs))

        _, unknown_tail = run_case(63, ("ok",), unknown=True)
        self.assertEqual(unknown_tail.status, "needs_reconciliation")
        self.assertIn("tool-call:u0", unknown_tail.evidence_refs)

        _, many_checks = run_case(63, ("ok",) * 63, run_id="programming-many-checks")
        self.assertGreaterEqual(
            sum(ref.startswith("verify:") for ref in many_checks.evidence_refs), 62,
        )

        _, timeout_tail = run_case(
            65, ("partial output\n[TIMEOUT 60s]",), run_id="programming-timeout",
        )
        self.assertEqual(timeout_tail.status, "rejected")
        self.assertTrue(any(ref.startswith("verify:b0:exit=None:")
                            for ref in timeout_tail.evidence_refs))

        timeout_outputs = ("ok",) * 62 + ("partial output\n[TIMEOUT 60s]",)
        _, timeout_many = run_case(
            1, timeout_outputs, run_id="programming-timeout-many",
        )
        self.assertEqual(timeout_many.status, "rejected")
        self.assertTrue(any(ref.startswith("verify:b62:exit=None:")
                            for ref in timeout_many.evidence_refs))
