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
        self.assertEqual(state.exhausted, set())
        state.restore({"questions": [{"id": "flag"}]}, invocations + [
            {"name": "submit_flag", "arguments": {"question_id": "flag"},
             "result": {"output": "❌ WRONG — {}"}}])
        self.assertEqual(state.attempt_counts, {"flag": 3})
        self.assertEqual(state.exhausted, {"flag"})
        # attempts_remaining 属于平台运行时字段，底座不再据此推断配额耗尽。
        state.restore({"questions": [{"id": "flag", "attempts_remaining": 0}]}, [])
        self.assertEqual(state.exhausted, set())


class PostSubmissionTests(unittest.TestCase):
    """平台提交不由底座发起：这里只保证不会替模型发请求或重试。"""

    def test_harness_does_not_post_or_retry_platform_submissions(self):
        calls = []

        def post(method, path, payload, timeout=30):
            calls.append(payload)
            return {"error": "HTTP Error 429: Too Many Requests",
                    "status_code": 429, "retry_after": 0}

        receipt = post_submission(post, instance_id="i", question_id="flag",
                                  answer="FLAG{x}", max_retry_delay=60,
                                  sleep=lambda _: None)
        self.assertEqual(calls, [])
        self.assertTrue(receipt["not_started"])
        self.assertIn("does not post platform submissions", receipt["error"])

    def test_cancel_prevents_any_request(self):
        class Cancel:
            def is_set(self):
                return True

        def post(*args, **kwargs):
            raise AssertionError("must not post")

        receipt = post_submission(post, instance_id="i", question_id="flag",
                                  answer="x", cancel_event=Cancel())
        self.assertTrue(receipt["not_started"])
        self.assertIn("does not post platform submissions", receipt["error"])

    def test_deadline_prevents_any_request(self):
        def post(*args, **kwargs):
            raise AssertionError("must not post")

        receipt = post_submission(post, instance_id="i", question_id="flag",
                                  answer="x", deadline=0)
        self.assertTrue(receipt["not_started"])
        self.assertIn("does not post platform submissions", receipt["error"])


class ReceiptTextTests(unittest.TestCase):
    def test_receipt_text_is_an_explicit_error_for_any_response(self):
        state = SubmissionState()
        texts = [
            submission_receipt_text(
                {"error": "submission not started because the run was cancelled.",
                 "not_started": True}, "flag", state),
            submission_receipt_text(
                {"error": "HTTP Error 429: Too Many Requests", "status_code": 429},
                "flag", state),
            submission_receipt_text({"error": "timeout"}, "flag", state),
        ]
        for text in texts:
            self.assertTrue(text.startswith("Error:"))
            self.assertIn("does not interpret platform receipts", text)
            self.assertIn("read its response yourself", text)
        self.assertEqual(state.attempt_counts, {})

    def test_third_rejection_stops_the_question(self):
        state = SubmissionState()
        for _ in range(2):
            self.assertFalse(state.record_rejection("flag"))
            self.assertTrue(state.can_submit("flag"))
        self.assertTrue(state.record_rejection("flag"))
        self.assertFalse(state.can_submit("flag"))
        self.assertEqual(state.attempt_counts, {"flag": 3})
        # 回执文案不再承担计数，只声明底座不解释平台回执。
        text = submission_receipt_text({"correct": False}, "flag", state)
        self.assertTrue(text.startswith("Error:"))
        self.assertIn("does not interpret platform receipts", text)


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
        worker_text = record_answer_text("flag", None, worker_mode=True)
        self.assertIn("kept in result.json", worker_text)
        self.assertNotIn("Router", worker_text)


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
    def test_local_verifier_decision_marks_task_solved(self):
        from agent_runtime.domains.ctf_runtime import ctf_task_fully_solved

        task = {"questions": [{"id": "flag", "answer_type": "flag",
                               "expected_answer": "FLAG{local_2026}"}]}
        solved = []
        _answer, decision, error = adjudicate_answer(
            task, "flag", "FLAG{local_2026}", verifier=LocalVerifier(task))
        self.assertIsNone(error)
        self.assertEqual(decision.status, "accepted")
        solved.append("flag")
        self.assertTrue(ctf_task_fully_solved(task, solved))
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
