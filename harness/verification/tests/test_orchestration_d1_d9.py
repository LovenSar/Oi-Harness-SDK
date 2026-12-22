"""D1-D9 编排与子代理：内置角色、fork 缓存、DAG 门控重分配、多寻址、路由与协作空间。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from hypothesis import given, settings, strategies as st

from oi_core.orchestration.fork_cache import ForkPrefixCache, fork_prefix_digest
from oi_core.orchestration.mailbox import MailboxStore
from oi_core.orchestration.roles import (
    BUILTIN_ROLE_NAMES,
    RoleRegistry,
    SubagentFactory,
)
from oi_core.orchestration.routing import (
    AddressBook,
    decide_worker_route,
    send_routed,
)
from oi_core.orchestration.scheduler import (
    DagOrchestrator,
    FailurePolicy,
    GateDecision,
)
from oi_core.orchestration.tasks import TaskNode, TaskPlan
from oi_core.orchestration.workspace import SharedWorkspace, SharedWorkspaceError
from oi_core.tasks.kernel import (
    ForkPrefix,
    RoleProfile,
    filter_tools_for_profile,
)
from oi_core.tasks.protocol import SUBTASK_CONTRACT_VERSION, SubtaskReceipt
from oi_core.tasks.subagent import SubagentRequest


def _prefix(tag: str = "") -> ForkPrefix:
    return ForkPrefix(b"sys" + tag.encode(), b"user", b"sctx", b"tools", b"fork")


def _receipt(node: TaskNode, outcome: str = "completed") -> SubtaskReceipt:
    return SubtaskReceipt(
        contract_version=SUBTASK_CONTRACT_VERSION,
        child_id=f"p:{node.task_id}", parent_id="parent",
        run_id="run-1", outcome=outcome, summary="ok")


class RoleFactoryTests(unittest.TestCase):
    def test_builtin_roles_exist_and_are_filtered(self) -> None:
        registry = RoleRegistry()
        self.assertEqual(set(BUILTIN_ROLE_NAMES),
                         {"explorer", "planner", "reviewer", "worker", "commander"})
        tools = ["read_file", "write_file", "spawn_subagent", "ask_user"]
        self.assertEqual(registry.filter_tools("reviewer", tools), ["read_file"])
        self.assertEqual(registry.filter_tools("explorer", tools), ["read_file"])
        filtered = registry.filter_tools("worker", tools)
        self.assertEqual(filtered, ["read_file", "write_file"])
        self.assertNotIn("spawn_subagent", filtered)
        self.assertEqual(filter_tools_for_profile(tools, None), tools)

    def test_factory_injection_and_custom_role(self) -> None:
        calls = []

        def builder(role_name, profile, task, overrides):
            calls.append((role_name, profile.max_turns, task, dict(overrides)))
            return SubagentRequest(task=task, label=profile.role, role=role_name,
                                   max_turns=profile.max_turns,
                                   metadata={"builder": "custom"})

        registry = RoleRegistry()
        registry.register("auditor", RoleProfile(
            role="auditor", allowed_tools=frozenset({"read_file"}), max_turns=3))
        factory = SubagentFactory(registry, request_builder=builder)
        request = factory.create("auditor", "review diff", max_model_tokens=100)
        self.assertEqual(request.role, "auditor")
        self.assertEqual(request.max_turns, 3)
        self.assertEqual(request.metadata, {"builder": "custom"})
        self.assertEqual(calls[0][0], "auditor")
        self.assertEqual(calls[0][3], {"max_model_tokens": 100})
        with self.assertRaises(KeyError):
            factory.create("missing", "x")
        with self.assertRaises(ValueError):
            factory.create("auditor", "  ")

    def test_default_factory_applies_profile_defaults(self) -> None:
        factory = SubagentFactory()
        request = factory.create("planner", "make plan")
        self.assertEqual(request.role, "planner")
        self.assertEqual(request.max_turns, 6)
        self.assertEqual(request.label, "planner")
        self.assertIsNone(request.metadata)

    def test_default_factory_does_not_mutate_override_metadata(self) -> None:
        registry = RoleRegistry()
        registry.register("modeled", RoleProfile(
            role="modeled", allowed_tools=None, max_turns=2, model="test-model"))
        factory = SubagentFactory(registry)
        metadata = {"owner": "caller"}
        request = factory.create("modeled", "do work", metadata=metadata)
        self.assertEqual(metadata, {"owner": "caller"})
        self.assertEqual(request.metadata, {"owner": "caller", "model": "test-model"})


class ForkCacheTests(unittest.TestCase):
    def test_hit_miss_reuse_and_eviction(self) -> None:
        cache = ForkPrefixCache(max_entries=2)
        hit, key = cache.lookup(_prefix("a"), source_session_id="s1", tokens=100)
        self.assertFalse(hit)
        self.assertEqual(len(key), 64)
        self.assertNotEqual(key, fork_prefix_digest(_prefix("b")))
        hit, _ = cache.lookup(_prefix("a"), source_session_id="s2", tokens=100)
        self.assertTrue(hit)
        cache.lookup(_prefix("b"), tokens=50)
        cache.lookup(_prefix("c"), tokens=50)
        hit, _ = cache.lookup(_prefix("a"), tokens=10)
        self.assertFalse(hit)
        stats = cache.stats()
        self.assertEqual((stats.attempts, stats.hits, stats.misses), (5, 1, 4))
        self.assertLessEqual(stats.entries, 2)
        self.assertAlmostEqual(stats.hit_rate, 0.2)
        self.assertAlmostEqual(stats.reuse_rate, 100 / 310)

    @given(tags=st.lists(st.text(alphabet="abc", max_size=3), max_size=20),
           tokens=st.integers(min_value=0, max_value=1000))
    @settings(max_examples=60, deadline=None)
    def test_hit_rate_bounded(self, tags, tokens: int) -> None:
        cache = ForkPrefixCache(max_entries=4)
        for index, tag in enumerate(tags):
            cache.lookup(_prefix(tag), tokens=tokens)
        stats = cache.stats()
        self.assertEqual(stats.hits + stats.misses, stats.attempts)
        self.assertGreaterEqual(stats.hit_rate, 0.0)
        self.assertLessEqual(stats.hit_rate, 1.0)
        self.assertLessEqual(stats.entries, 4)


class SchedulerTests(unittest.TestCase):
    def test_gate_blocks_and_dependency_propagation(self) -> None:
        calls = []

        def runner(node, grant):
            calls.append(node.task_id)
            return _receipt(node)

        def gate(plan, node, receipts):
            if node.task_id == "second":
                return GateDecision(False, "needs human review")
            return True

        plan = TaskPlan("p", (
            TaskNode("first", "a"),
            TaskNode("second", "a", depends_on=("first",)),
            TaskNode("third", "a", depends_on=("second",)),
        ))
        receipts = DagOrchestrator(runner, gate=gate).run(plan)
        self.assertEqual(calls, ["first"])
        self.assertEqual([r.outcome for r in receipts],
                         ["completed", "blocked", "blocked"])
        self.assertIn("human review", receipts[1].reason)
        self.assertIn("dependency", receipts[2].reason)

    def test_failure_retry_reassigns_adapter(self) -> None:
        seen = []

        def runner(node, grant):
            seen.append(node.adapter)
            if node.adapter == "a":
                return _receipt(node, "failed")
            return _receipt(node, "completed")

        policy = FailurePolicy(max_attempts=2, reassign={"a": ("b",)})
        plan = TaskPlan("p", (TaskNode("work", "a"),))
        receipts = DagOrchestrator(runner, failure_policy=policy).run(plan)
        self.assertEqual(seen, ["a", "b"])
        self.assertEqual(receipts[0].outcome, "completed")

    def test_retry_cap_stops_and_non_retryable_not_retried(self) -> None:
        seen = []

        def runner(node, grant):
            seen.append(node.adapter)
            return _receipt(node, "failed")

        plan = TaskPlan("p", (TaskNode("work", "a"),))
        receipts = DagOrchestrator(
            runner, failure_policy=FailurePolicy(max_attempts=3)).run(plan)
        self.assertEqual(seen, ["a", "a", "a"])
        self.assertEqual(receipts[0].outcome, "failed")
        seen.clear()
        receipts = DagOrchestrator(
            runner, failure_policy=FailurePolicy(
                max_attempts=3, retryable_outcomes=frozenset({"timed_out"}))).run(plan)
        self.assertEqual(seen, ["a"])
        self.assertEqual(receipts[0].outcome, "failed")


class RoutingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = MailboxStore(Path(self._tmp.name) / "mailbox.sqlite3")

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_direct_alias_group_broadcast(self) -> None:
        book = AddressBook()
        book.register_alias("lead", "worker-1")
        book.register_group("team", ["worker-1", "worker-2", "worker-2"])
        self.assertEqual(book.resolve("commander").recipients, ("router",))
        self.assertEqual(book.resolve("lead").recipients, ("worker-1",))
        self.assertEqual(book.resolve("@team").recipients, ("worker-1", "worker-2"))
        self.assertEqual(set(book.resolve("*").recipients), {"worker-1", "worker-2"})
        direct = send_routed(self.store, book, sender="main", target="worker-1",
                             text="hello")
        self.assertEqual(direct["mode"], "direct")
        self.assertEqual(self.store.poll("worker-1")["messages"][0]["payload"]["text"],
                         "hello")
        group = send_routed(self.store, book, sender="main", target="@team",
                            text="broadcast group")
        self.assertEqual(group["mode"], "group")
        self.assertEqual(len(group["messages"]), 2)
        all_sent = send_routed(self.store, book, sender="main", target="*",
                               text="all")
        self.assertEqual(all_sent["mode"], "broadcast")
        self.assertEqual(len(all_sent["messages"]), 2)
        with self.assertRaises(Exception):
            book.resolve("@unknown")
        with self.assertRaises(Exception):
            send_routed(self.store, book, sender="main", target="worker-1", text="")
        with self.assertRaises(Exception):
            send_routed(self.store, book, sender="worker-1", target="worker-1",
                        text="self")

    def test_stop_resume_route_policy(self) -> None:
        queue: list[str] = []
        queued = decide_worker_route(running=True, instruction="keep going",
                                     queue=queue, kind="note")
        self.assertEqual(queued["action"], "queue")
        self.assertFalse(queued["interrupt"])
        stopped = decide_worker_route(running=True, instruction="stop now",
                                      queue=queue, kind="cancel")
        self.assertEqual(stopped["action"], "queue")
        self.assertTrue(stopped["interrupt"])
        resumed = decide_worker_route(running=False, instruction="continue task",
                                      queue=queue, payload={"interrupt": True})
        self.assertEqual(resumed["action"], "resume")
        self.assertEqual(resumed["prompt"], "continue task")
        self.assertTrue(resumed["interrupt"])
        self.assertEqual(queue, ["keep going", "stop now"])


class SharedWorkspaceTests(unittest.TestCase):
    def test_namespace_isolation_revision_and_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            clock = [100.0]

            def now() -> float:
                clock[0] += 1.0
                return clock[0]

            workspace = SharedWorkspace(Path(temp), clock=now)
            first = workspace.publish("team-a", "out/result.txt", "v1", author="alice")
            self.assertEqual((first.revision, first.owner), (1, "alice"))
            second = workspace.publish("team-a", "out/result.txt", "v2", author="alice")
            self.assertEqual(second.revision, 2)
            self.assertEqual(workspace.read("team-a", "out/result.txt"), "v2")
            self.assertEqual(workspace.read("team-b", "out/result.txt"), "")
            workspace.publish("team-b", "out/result.txt", "other", author="bob")
            self.assertEqual(workspace.read("team-b", "out/result.txt"), "other")
            self.assertEqual(len(workspace.list_artifacts("team-a")), 1)
            with self.assertRaises(SharedWorkspaceError):
                workspace.publish("team-a", "out/result.txt", "hijack", author="bob")
            handed = workspace.handoff("team-a", "out/result.txt",
                                       actor="alice", to_agent="bob")
            self.assertEqual(handed.owner, "bob")
            updated = workspace.publish("team-a", "out/result.txt", "v3", author="bob")
            self.assertEqual(updated.revision, 3)
            with self.assertRaises(SharedWorkspaceError):
                workspace.publish("team-a", "../escape.txt", "x", author="bob")
            with self.assertRaises(SharedWorkspaceError):
                workspace.publish("team-a", "/abs.txt", "x", author="bob")
            with self.assertRaises(SharedWorkspaceError):
                workspace.publish("bad/ns", "ok.txt", "x", author="bob")
            with self.assertRaises(SharedWorkspaceError):
                workspace.handoff("team-a", "missing.txt", actor="bob", to_agent="eve")
            self.assertEqual(len(workspace.list_artifacts()), 2)


if __name__ == "__main__":
    unittest.main()