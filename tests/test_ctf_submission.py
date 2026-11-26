import unittest

from agent_runtime.domains.ctf_submission import (
    SubmissionState, adjudicate_answer, local_answer_verifier,
    post_submission, record_answer_text, submission_receipt_text,
    submission_rejection_limit)
from agent_runtime.verifier import LocalVerifier, normalize_answer, submission_value


class SubmissionStateTests(unittest.TestCase):
    def test_rejection_cap_marks_question_exhausted(self):
        state = SubmissionState()
        self.assertTrue(state.can_submit("flag"))
        self.assertFalse(state.record_rejection("flag"))
        self.assertFalse(state.record_rejection("flag"))
        self.assertTrue(state.record_rejection("flag"))
        self.assertEqual(state.attempt_counts, {"flag": 3})
        self.assertFalse(state.can_submit("flag"))

    def test_unlimited_cap_never_exhausts(self):
        state = SubmissionState(max_rejections=None)
        for _ in range(5):
            self.assertFalse(state.record_rejection("flag"))
        self.assertTrue(state.can_submit("flag"))

    def test_two_states_do_not_share_counters(self):
        first, second = SubmissionState(), SubmissionState()
        first.record_rejection("flag")
        self.assertEqual(first.attempt_counts, {"flag": 1})
        self.assertEqual(second.attempt_counts, {})
        self.assertEqual(second.exhausted, set())

    def test_restore_rebuilds_counts_from_ledger(self):
        invocations = [
            {"name": "submit_flag", "arguments": {"question_id": "flag"},
             "result": {"output": "❌ WRONG — {}"}},
            {"name": "submit_flag", "arguments": {},
             "result": {"output": "❌ WRONG — {}"}},
            {"name": "submit_flag", "arguments": {"question_id": "flag"},
             "result": {"output": "✅ CORRECT — {}"}},
            {"name": "bash", "arguments": {}, "result": {"output": "❌ WRONG"}},
        ]
        state = SubmissionState()
        state.restore({"questions": [{"id": "flag"}]}, invocations)
        self.assertEqual(state.attempt_counts, {"flag": 2})
        state.restore({"questions": [{"id": "flag", "attempts_remaining": 0}]}, [])
        self.assertEqual(state.exhausted, {"flag"})


class PostSubmissionTests(unittest.TestCase):
    def test_retries_429_then_succeeds(self):
        calls = []

        def post(method, path, payload, timeout=30):
            calls.append(payload)
            if len(calls) == 1:
                return {"error": "HTTP Error 429: Too Many Requests",
                        "status_code": 429, "retry_after": 0}
            return {"correct": True}

        receipt = post_submission(post, instance_id="i", question_id="flag",
                                  answer="FLAG{x}", max_retry_delay=60,
                                  sleep=lambda _: None)
        self.assertEqual(len(calls), 2)
        self.assertTrue(receipt["correct"])

    def test_cancel_prevents_any_request(self):
        class Cancel:
            def is_set(self):
                return True

        def post(*args, **kwargs):
            raise AssertionError("must not post")

        receipt = post_submission(post, instance_id="i", question_id="flag",
                                  answer="x", cancel_event=Cancel())
        self.assertTrue(receipt["not_started"])
        self.assertIn("cancelled", receipt["error"])

    def test_deadline_prevents_any_request(self):
        def post(*args, **kwargs):
            raise AssertionError("must not post")

        receipt = post_submission(post, instance_id="i", question_id="flag",
                                  answer="x", deadline=0)
        self.assertTrue(receipt["not_started"])
        self.assertIn("deadline", receipt["error"])


class ReceiptTextTests(unittest.TestCase):
    def test_error_contracts(self):
        state = SubmissionState()
        not_started = submission_receipt_text(
            {"error": "submission not started because the run was cancelled.",
             "not_started": True}, "flag", state)
        self.assertTrue(not_started.startswith("Error: submission not started — "))
        limited = submission_receipt_text(
            {"error": "HTTP Error 429: Too Many Requests", "status_code": 429},
            "flag", state)
        self.assertTrue(limited.startswith("Error: submission rejected by rate limit — "))
        unknown = submission_receipt_text({"error": "timeout"}, "flag", state)
        self.assertTrue(unknown.startswith("Error: submission outcome unknown — "))
        self.assertEqual(state.attempt_counts, {})

    def test_third_rejection_stops_the_question(self):
        state = SubmissionState()
        for _ in range(2):
            text = submission_receipt_text({"correct": False}, "flag", state)
            self.assertTrue(text.startswith("❌ WRONG — "))
        text = submission_receipt_text({"correct": False}, "flag", state)
        self.assertIn("3 rejected attempts for 'flag'", text)
        self.assertFalse(state.can_submit("flag"))


class AdjudicationTests(unittest.TestCase):
    def setUp(self):
        self.task = {"questions": [
            {"id": "flag", "answer_type": "flag", "expected_answer": "FLAG{local_2026}"}]}

    def test_local_verifier_accepts_and_rejects(self):
        verifier = local_answer_verifier(self.task)
        self.assertIsInstance(verifier, LocalVerifier)
        answer, decision, error = adjudicate_answer(
            self.task, "flag", "FLAG{local_2026}", verifier=verifier)
        self.assertIsNone(error)
        self.assertEqual(decision.status, "accepted")
        self.assertEqual(answer, "FLAG{local_2026}")
        _answer, decision, error = adjudicate_answer(
            self.task, "flag", "FLAG{wrong}", verifier=verifier)
        self.assertEqual(decision.status, "rejected")
        self.assertTrue(error.startswith("Error:"))

    def test_shape_error_short_circuits_verifier(self):
        _answer, decision, error = adjudicate_answer(
            self.task, "flag", "flag{example}", verifier=LocalVerifier(self.task))
        self.assertIsNone(decision)
        self.assertIn("placeholder", error)

    def test_record_answer_text_distinguishes_modes(self):
        verifier = LocalVerifier(self.task)
        _answer, decision, _error = adjudicate_answer(
            self.task, "flag", "FLAG{local_2026}", verifier=verifier)
        self.assertIn("local verifier", record_answer_text(
            "flag", decision, worker_mode=False))
        self.assertEqual(record_answer_text("flag", None, worker_mode=False),
                         "Recorded answer for 'flag'.")
        self.assertIn("Router verifies", record_answer_text(
            "flag", None, worker_mode=True))


class RejectionPolicyTests(unittest.TestCase):
    def test_platform_default_is_three(self):
        self.assertEqual(submission_rejection_limit({}, environ={}), 3)
        self.assertEqual(SubmissionState.for_task({}, environ={}).max_rejections, 3)

    def test_local_task_can_disable_the_cap(self):
        task = {"submission": {"max_rejections": 0}}
        state = SubmissionState.for_task(task, environ={})
        self.assertIsNone(state.max_rejections)
        for _ in range(4):
            self.assertFalse(state.record_rejection("flag"))
        self.assertTrue(state.can_submit("flag"))
        null_task = {"submission": {"max_rejections": None}}
        self.assertIsNone(submission_rejection_limit(null_task, environ={}))

    def test_environment_override(self):
        self.assertIsNone(submission_rejection_limit(
            {}, environ={"CHAMPION_MAX_SUBMISSION_REJECTIONS": "off"}))
        self.assertEqual(submission_rejection_limit(
            {}, environ={"CHAMPION_MAX_SUBMISSION_REJECTIONS": "5"}), 5)

    def test_invalid_policy_is_rejected(self):
        for value in ("abc", -1, True):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    submission_rejection_limit(
                        {"submission": {"max_rejections": value}}, environ={})


class FullySolvedSemanticsTests(unittest.TestCase):
    def test_local_and_platform_decisions_both_mark_task_solved(self):
        from agent_runtime.domains.ctf import PlatformVerifier
        from agent_runtime.domains.ctf_runtime import ctf_task_fully_solved

        task = {"questions": [{"id": "flag", "answer_type": "flag",
                               "expected_answer": "FLAG{local_2026}"}]}
        solved = []
        _answer, decision, error = adjudicate_answer(
            task, "flag", "FLAG{local_2026}", verifier=LocalVerifier(task))
        self.assertIsNone(error)
        if decision.status == "accepted":
            solved.append("flag")
        self.assertTrue(ctf_task_fully_solved(task, solved))

        platform = PlatformVerifier(
            lambda question_id, answer: {"correct": True, "question_id": question_id})
        decision = platform.verify("flag", "FLAG{local_2026}")
        self.assertEqual(decision.status, "accepted")
        self.assertTrue(ctf_task_fully_solved(task, ["flag"]))
        self.assertFalse(ctf_task_fully_solved(task, []))


class SubmissionAliasTests(unittest.TestCase):
    """submit_flag 与 record_answer 共用同一答案取值与多选归一逻辑。"""

    def test_accepts_every_answer_alias_key(self):
        for key in ("flag", "answer", "answers", "value", "text"):
            with self.subTest(key=key):
                self.assertEqual(
                    submission_value({key: "FLAG{alias}"}), "FLAG{alias}")

    def test_multi_select_answer_is_normalized_to_canonical_choices(self):
        task = {"questions": [{"id": "technique", "mode": "multi_select",
                               "choices": ["ssrf", "lfi", "xss"]}]}
        self.assertEqual(
            normalize_answer(task, "technique", "SSRF,lfi"), ["ssrf", "lfi"])
        self.assertEqual(
            normalize_answer(task, "technique", ["XSS", "lfi"]), ["xss", "lfi"])

    def test_single_select_answer_is_stripped(self):
        task = {"questions": [{"id": "flag", "mode": "single_select",
                               "choices": ["idor"]}]}
        self.assertEqual(normalize_answer(task, "flag", "  idor  "), "idor")


if __name__ == "__main__":
    unittest.main()
