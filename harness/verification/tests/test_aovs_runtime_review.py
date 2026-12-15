from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from harness.legacy_apps.brain.aovs.providers import Adapter, parse_result
from harness.legacy_apps.brain.aovs.service import Workbench
from harness.legacy_apps.brain.aovs.util import dumps


def review_response(calls):
    tool_calls = [{
        "id": f"review-{index}",
        "type": "function",
        "function": {"name": name, "arguments": dumps(arguments)},
    } for index, (name, arguments) in enumerate(calls)]
    return parse_result("chat", {"choices": [{"message": {
        "role": "assistant", "tool_calls": tool_calls, "content": None,
    }, "finish_reason": "tool_calls"}], "usage": {
        "prompt_tokens": 100, "completion_tokens": 30,
    }})


class AOVSCoreReviewTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.workbench = Workbench(Path(self.temporary.name), lock=False, runtime_mode="core")
        self.project = self.workbench.store.create_project("review runtime", "test", False)

    def tearDown(self):
        self.workbench.close()
        self.temporary.cleanup()

    def test_review_model_and_restricted_tools_use_shared_runtime(self):
        model_tools = {"names": set()}
        requests = []

        class ReviewAdapter(Adapter):
            def complete(inner, _profile, _key, body, meta=None, **_kwargs):
                if not (meta or {}).get("review"):
                    raise AssertionError("unexpected non-review model call")
                requests.append(meta)
                model_tools["names"] = {
                    tool["function"]["name"] for tool in body.get("tools", [])
                }
                return review_response([
                    ("review_action", {"action": "finding", "payload_json": dumps({
                        "title": "缺少跨平台验证", "severity": "blocker",
                        "evidence": "只提供了 Linux 结果", "remedy": "补充 Windows 验收",
                    })}),
                    ("review_action", {"action": "finish", "payload_json": dumps({
                        "summary": "存在待解决的阻断项",
                    })}),
                ])

        self.workbench.engine.adapter = ReviewAdapter()
        store = self.workbench.store
        run = store.create_run(self.project["id"], "审查报告", ["demo"], "demo")
        checkpoint = run["checkpoint"]
        checkpoint.update({"history": [], "phase": "review",
                           "project_revision": store.project(self.project["id"])["revision"]})
        store.update_run(run["id"], status="running", report="待审查报告", checkpoint=checkpoint)

        self.workbench.engine.reviewer.run(run["id"])

        session_id = f"aovs-{run['id']}-review-0-demo"
        runtime_session = self.workbench.runtime_store.get_session(session_id)
        self.assertIsNotNone(runtime_session)
        self.assertIn("review_action", model_tools["names"])
        self.assertNotIn("write_file", model_tools["names"])
        self.assertNotIn("ctfy_action", model_tools["names"])
        self.assertEqual(len(requests), 1)
        runtime_runs = self.workbench.runtime_store.list_runs(session_id)
        self.assertEqual(len(runtime_runs), 1)
        invocations = self.workbench.runtime_store.list_tool_invocations(runtime_runs[0]["run_id"])
        self.assertEqual([item["name"] for item in invocations], ["review_action", "review_action"])
        self.assertEqual(store.run(run["id"])["status"], "needs_review")
        findings = store.objects(self.project["id"], "finding")
        self.assertEqual(sum(item["body"].get("title") == "缺少跨平台验证"
                             for item in findings), 1)
        self.assertEqual(store.operation_snapshot(
            f"{run['id']}:review:0:review-0")["status"], "done")
        self.assertEqual(store.operation_snapshot(
            f"{run['id']}:review:0:review-1")["status"], "done")

    def test_review_approval_is_linked_and_resumes_without_replaying_the_batch(self):
        suite = self.workbench.workspace.acceptance.install(self.project["id"], {
            "title": "受保护检查", "python_tests": {"test_a.py": "pass"},
        })
        requests = []

        class ReviewAdapter(Adapter):
            def complete(inner, _profile, _key, _body, meta=None, **_kwargs):
                if not (meta or {}).get("review"):
                    raise AssertionError("unexpected non-review model call")
                requests.append(meta)
                if len(requests) == 1:
                    return review_response([
                        ("review_action", {"action": "request_tests", "payload_json": dumps({
                            "suite_id": suite["id"],
                        })}),
                        ("read_source", {"source_id": "missing", "start_line": 1,
                                         "max_lines": 1}),
                    ])
                return review_response([("review_action", {
                    "action": "finish", "payload_json": dumps({
                        "summary": "测试未获批准，不能声称通过",
                    }),
                })])

        self.workbench.engine.adapter = ReviewAdapter()
        store = self.workbench.store
        run = store.create_run(self.project["id"], "需要人工批准的审查", ["demo"], "demo")
        checkpoint = run["checkpoint"]
        checkpoint.update({"history": [], "phase": "review",
                           "project_revision": store.project(self.project["id"])["revision"]})
        store.update_run(run["id"], status="running", report="待审查报告", checkpoint=checkpoint)

        self.workbench.engine.reviewer.run(run["id"])

        waiting = store.run(run["id"])
        self.assertEqual(waiting["status"], "awaiting_approval", repr(waiting))
        pending = waiting["checkpoint"]["review_state"]["pending"]
        self.assertEqual(pending["results"][0]["result"]["status"],
                         "pending_user_approval")
        approval = store.approvals(self.project["id"])[0]
        self.workbench.workspace.decide(approval["id"], False)
        self.workbench.engine.resume(run["id"])
        finished = self.workbench.engine.wait(run["id"], timeout=60)

        self.assertEqual(finished["status"], "needs_review", finished["error"])
        self.assertEqual(len(requests), 2)
        self.assertEqual(len(store.approvals(self.project["id"])), 1)
        runtime_runs = self.workbench.runtime_store.list_runs(
            f"aovs-{run['id']}-review-0-demo",
        )
        invocations = self.workbench.runtime_store.list_tool_invocations(
            runtime_runs[0]["run_id"],
        )
        self.assertEqual([item["result"]["status"] for item in invocations],
                         ["approval_required", "not_started"])

    def test_review_runtime_rejects_a_provider_write_tool_call(self):
        workspace = self.workbench.workspace.root(self.project["id"])
        target = workspace / "review-must-not-write.txt"
        requests = []

        class ReviewAdapter(Adapter):
            def complete(inner, _profile, _key, _body, meta=None, **_kwargs):
                if not (meta or {}).get("review"):
                    raise AssertionError("unexpected non-review model call")
                requests.append(meta)
                if len(requests) == 1:
                    return review_response([("write_file", {
                        "path": target.as_posix(), "content": "forbidden",
                        "expected_sha256": "missing",
                    })])
                return review_response([("review_action", {
                    "action": "finish", "payload_json": dumps({
                        "summary": "未执行未授权写入",
                    }),
                })])

        self.workbench.engine.adapter = ReviewAdapter()
        store = self.workbench.store
        run = store.create_run(self.project["id"], "审查不得改文件", ["demo"], "demo")
        checkpoint = run["checkpoint"]
        checkpoint.update({"history": [], "phase": "review",
                           "project_revision": store.project(self.project["id"])["revision"]})
        store.update_run(run["id"], status="running", report="待审查报告", checkpoint=checkpoint)

        self.workbench.engine.reviewer.run(run["id"])

        self.assertFalse(target.exists())
        self.assertEqual(len(requests), 2)
        session_id = f"aovs-{run['id']}-review-0-demo"
        runtime_run = self.workbench.runtime_store.list_runs(session_id)[0]
        invocation = self.workbench.runtime_store.list_tool_invocations(
            runtime_run["run_id"],
        )[0]
        self.assertEqual(invocation["result"]["status"], "rejected")

    def test_review_recovery_reuses_saved_response_after_domain_checkpoint_failure(self):
        requests = []

        class ReviewAdapter(Adapter):
            def complete(inner, _profile, _key, _body, meta=None, **_kwargs):
                if not (meta or {}).get("review"):
                    raise AssertionError("unexpected non-review model call")
                requests.append(meta)
                return review_response([
                    ("review_action", {"action": "finding", "payload_json": dumps({
                        "title": "不得重复创建", "severity": "warning",
                        "evidence": "恢复路径检查", "remedy": "检查既有操作回执",
                    })}),
                    ("review_action", {"action": "finish", "payload_json": dumps({
                        "summary": "检查结束",
                    })}),
                ])

        engine = self.workbench.engine
        engine.adapter = ReviewAdapter()
        store = self.workbench.store
        run = store.create_run(self.project["id"], "恢复审查", ["demo"], "demo")
        checkpoint = run["checkpoint"]
        checkpoint.update({"history": [], "phase": "review",
                           "project_revision": store.project(self.project["id"])["revision"]})
        store.update_run(run["id"], report="待审查报告", checkpoint=checkpoint)
        original_update = store.update_run
        failure = {"raised": False}

        def fail_after_runtime_results(run_id, **fields):
            saved = fields.get("checkpoint") or {}
            review_state = saved.get("review_state") or {}
            pending = review_state.get("pending") or {}
            if pending.get("runtime_results_committed") and not failure["raised"]:
                failure["raised"] = True
                raise OSError("injected review checkpoint failure")
            return original_update(run_id, **fields)

        store.update_run = fail_after_runtime_results
        try:
            engine.start(run["id"])
            failed = engine.wait(run["id"], timeout=60)
        finally:
            store.update_run = original_update

        self.assertTrue(failure["raised"])
        self.assertEqual(failed["status"], "error")
        self.assertEqual(store.operation_snapshot(
            f"{run['id']}:review:0:review-0")["status"], "done")
        findings = store.objects(self.project["id"], "finding")
        self.assertEqual(sum(item["body"].get("title") == "不得重复创建"
                             for item in findings), 1)

        engine.resume(run["id"])
        resumed = engine.wait(run["id"], timeout=60)

        self.assertEqual(resumed["status"], "needs_review", resumed["error"])
        self.assertEqual(len(requests), 1)
        findings = store.objects(self.project["id"], "finding")
        self.assertEqual(sum(item["body"].get("title") == "不得重复创建"
                             for item in findings), 1)
