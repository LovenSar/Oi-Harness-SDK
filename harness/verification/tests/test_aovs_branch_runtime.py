from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from harness.legacy_apps.brain.aovs.providers import Adapter, parse_result
from harness.legacy_apps.brain.aovs.service import Workbench
from harness.legacy_apps.brain.aovs.util import dumps


class BranchRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.workbench = Workbench(Path(self.temporary.name), lock=False,
                                   runtime_mode="core")
        self.project = self.workbench.store.create_project("branch runtime", "test", False)
        self.source = self.workbench.store.add_source(
            self.project["id"], "source", "LINE ONE\nLINE TWO", "source:branch-test",
        )

    def tearDown(self):
        self.workbench.close()
        self.temporary.cleanup()

    def _run(self):
        store = self.workbench.store
        run = store.create_run(self.project["id"], "branch target", ["demo"])
        store.set_options(run["id"], {
            "search_mode": "best_of", "branch_width": 2,
            "branch_tool_turns": 1, "probe_fraction": 0.5,
        })
        store.update_run(run["id"], status="running")
        return store.run(run["id"])

    @staticmethod
    def _response(*, text="", calls=()):
        tool_calls = [{
            "id": f"branch-call-{index}", "type": "function",
            "function": {"name": name, "arguments": dumps(arguments)},
        } for index, (name, arguments) in enumerate(calls)]
        message = {"role": "assistant", "content": text or None}
        if tool_calls:
            message["tool_calls"] = tool_calls
        return parse_result("chat", {"choices": [{
            "message": message,
            "finish_reason": "tool_calls" if tool_calls else "stop",
        }], "usage": {"prompt_tokens": 100, "completion_tokens": 30}})

    def test_branch_and_selection_turns_use_shared_runtime_and_snapshot_tools(self):
        requests = []
        by_arm = {}
        source_id = self.source["id"]

        class BranchAdapter(Adapter):
            def complete(inner, _profile, _key, body, meta=None, **_kwargs):
                meta = meta or {}
                requests.append((meta, body))
                if meta.get("branch"):
                    arm = meta["arm"]
                    turn = by_arm.get(arm, 0)
                    by_arm[arm] = turn + 1
                    if turn == 0:
                        self.assertTrue(body.get("tools"))
                        return BranchRuntimeTests._response(calls=[
                            ("read_source", {
                                "source_id": source_id, "start_line": 1, "max_lines": 1,
                            }),
                            ("write_file", {
                                "path": "forbidden.txt", "content": "must not write",
                                "expected_sha256": "missing",
                            }),
                        ])
                    self.assertFalse(body.get("tools"))
                    return BranchRuntimeTests._response(
                        text=f"候选保留原文条件与限制。[{source_id}:L1-L1]",
                    )
                if meta.get("selection"):
                    self.assertFalse(body.get("tools"))
                    return BranchRuntimeTests._response(text=dumps({
                        "winner": meta["candidate_ids"][0], "findings": [],
                    }))
                raise AssertionError(f"unexpected model stage: {meta}")

        self.workbench.engine.adapter = BranchAdapter()
        run = self._run()
        profile = self.workbench.config.profile("demo")

        outcome = self.workbench.engine.explorer.run(
            run["id"], profile, "branch instructions", [], "best_of",
        )

        candidates = self.workbench.store.objects(self.project["id"], "candidate")
        self.assertEqual(len(candidates), 2)
        self.assertEqual(sum(item["status"] == "selected" for item in candidates), 1)
        self.assertEqual(len([item for item in requests if item[0].get("branch")]), 4)
        self.assertEqual(len([item for item in requests if item[0].get("selection")]), 1)
        for candidate in candidates:
            session_id = candidate["body"]["runtime_session_id"]
            session = self.workbench.runtime_store.get_session(session_id)
            self.assertEqual(session["metadata"]["stage"], "branch")
            self.assertEqual(session["metadata"]["execution_profile"], "local")
            self.assertEqual(len(candidate["body"]["runtime_run_ids"]), 2)
            run_id = candidate["body"]["runtime_run_ids"][0]
            invocations = self.workbench.runtime_store.list_tool_invocations(run_id)
            self.assertEqual([item["name"] for item in invocations],
                             ["read_source", "write_file"])
            self.assertEqual(invocations[0]["state"], "result_committed")
            self.assertEqual(invocations[1]["state"], "not_started_result_committed")
            task = self.workbench.runtime_store.task_by_request(
                session_id, f"{run['id']}:branch:branch:{candidate['id']}")
            self.assertIsNotNone(task)
            self.assertEqual(task["task_id"], session_id)
            self.assertEqual(task["generation"], 2)
            self.assertEqual(task["status"], "completed")
            self.assertEqual(
                task["budget"]["input_budget"], profile["input_budget"])
            self.assertEqual(
                task["budget"]["context_window_tokens"],
                profile["context_window"] - profile["context_safety_margin"])
            self.assertEqual(task["budget"]["max_seconds"], run["max_seconds"])
            self.assertEqual(
                len(self.workbench.runtime_store.list_task_runs(session_id)), 2)
        self.assertEqual(self.workbench.workspace.files(self.project["id"]), [])
        selection_id = outcome["runtime_session_ids"]["selection"]
        self.assertTrue(selection_id)
        selection_session = self.workbench.runtime_store.get_session(selection_id)
        self.assertEqual(selection_session["metadata"]["stage"], "selection")
        selection_run = self.workbench.runtime_store.list_runs(selection_id)[0]
        self.assertEqual(self.workbench.runtime_store.list_tool_invocations(
            selection_run["run_id"],
        ), [])
        selection_task = self.workbench.runtime_store.task_by_request(
            selection_id, f"{run['id']}:branch:selection:selection")
        self.assertIsNotNone(selection_task)
        self.assertEqual(selection_task["task_id"], selection_id)
        self.assertEqual(selection_task["generation"], 1)
        self.assertEqual(selection_task["status"], "completed")
        self.assertEqual(
            len(self.workbench.runtime_store.list_task_runs(selection_id)), 1)

        request_count = len(requests)
        repeated = self.workbench.engine.explorer.run(
            run["id"], profile, "branch instructions", [], "best_of",
        )
        self.assertTrue(repeated["reused"])
        self.assertEqual(repeated["selected_id"], outcome["selected_id"])
        self.assertEqual(repeated["candidate_ids"], outcome["candidate_ids"])
        self.assertEqual(len(requests), request_count)

        self.workbench.store.add_source(
            self.project["id"], "new source", "NEW LINE", "source:branch-test-new",
        )
        stale = self.workbench.engine.explorer.run(
            run["id"], profile, "branch instructions", [], "best_of",
        )
        self.assertIn("快照", stale["skipped"])
        self.assertNotIn("selected_id", stale)
        self.assertEqual(len(requests), request_count)

    def test_interrupted_search_is_not_replayed(self):
        run = self._run()
        self.workbench.store.put_object(
            self.project["id"], "search_session",
            {"step": run["step"], "mode": "best_of", "snapshot":
             self.workbench.store.knowledge_snapshot(self.project["id"])},
            run["id"], "interrupted", "search-interrupted",
        )
        requests = []

        class UnexpectedAdapter(Adapter):
            def complete(inner, *_args, **_kwargs):
                requests.append(True)
                raise AssertionError("an interrupted branch call must not be replayed")

        self.workbench.engine.adapter = UnexpectedAdapter()
        outcome = self.workbench.engine.explorer.run(
            run["id"], self.workbench.config.profile("demo"),
            "branch instructions", [], "best_of",
        )

        self.assertIn("不自动重放", outcome["skipped"])
        self.assertEqual(requests, [])
        self.assertEqual(self.workbench.store.objects(self.project["id"], "candidate"), [])

    def test_completed_search_with_invalid_snapshot_is_not_replayed(self):
        run = self._run()
        self.workbench.store.put_object(
            self.project["id"], "search_session",
            {"step": run["step"], "mode": "best_of", "candidate_ids": [],
             "selected_id": None, "snapshot": []},
            run["id"], "completed", "search-corrupt-snapshot",
        )
        requests = []

        class UnexpectedAdapter(Adapter):
            def complete(inner, *_args, **_kwargs):
                requests.append(True)
                raise AssertionError("a saved search with invalid evidence must not replay")

        self.workbench.engine.adapter = UnexpectedAdapter()
        outcome = self.workbench.engine.explorer.run(
            run["id"], self.workbench.config.profile("demo"),
            "branch instructions", [], "best_of",
        )

        self.assertIn("不自动重放", outcome["skipped"])
        self.assertEqual(requests, [])
