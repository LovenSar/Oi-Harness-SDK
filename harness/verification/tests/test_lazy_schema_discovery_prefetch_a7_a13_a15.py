"""A7 延迟发现、A13 并行预取、A15 惰性工具 schema 的验收用例。"""
from __future__ import annotations

import threading
import time
import unittest
from typing import Any, Mapping, Sequence
from unittest import mock

from adapters.model.anthropic_messages import AnthropicMessagesAdapter
from adapters.model.openai_chat import OpenAIChatAdapter
from oi_core.contracts import ModelResponse, RunStatus, ToolCall
from oi_core.engine import AgentRuntime
from oi_core.policy import AllowAllPolicy
from oi_core.prefetch import ParallelPrefetcher
from oi_core.tools import TOOL_SPECS, ToolCatalog, ToolEffect, ToolSpec


PROBE = ToolSpec("probe", required=("q",), read_only=True, parallel_safe=True,
                 aliases=("check",), effect=ToolEffect.READ)
MUTATE = ToolSpec("mutate", required=("q",), read_only=False, parallel_safe=False,
                  effect=ToolEffect.WRITE)
SPECS: Mapping[str, ToolSpec] = {spec.name: spec for spec in (PROBE, MUTATE)}


def _history(*calls: ToolCall) -> tuple[dict[str, Any], ...]:
    return ({"role": "assistant", "content": "",
             "tool_calls": [{"id": c.id, "name": c.name,
                             "arguments": dict(c.arguments)} for c in calls]},)


class _RecordingTools:
    def __init__(self) -> None:
        self.executed: list[str] = []

    def execute(self, call: ToolCall) -> str:
        self.executed.append(call.name)
        return f"ok:{call.name}"

    @staticmethod
    def format_tool_results(results: Any) -> tuple[dict[str, Any], ...]:
        return ({"role": "user", "content": [
            {"id": r.call_id, "name": r.name, "status": r.status,
             "output": r.output} for r in results]},)


class _ScriptedModel:
    """先规划工具调用，再收尾；用于验证发现后的工具运行时可执行。"""

    def __init__(self, *, emit_tool: str | None = None,
                 tool_q: str = "x") -> None:
        self.turn = 0
        self.emit_tool = emit_tool
        self.tool_q = tool_q

    def complete(self, messages: Sequence[Mapping[str, Any]]) -> ModelResponse:
        return self.complete_with_context(messages, None)

    def complete_with_context(self, messages: Sequence[Mapping[str, Any]],
                              request_context: Any = None) -> ModelResponse:
        self.turn += 1
        if self.turn == 1 and self.emit_tool:
            call = ToolCall("call_1", self.emit_tool, {"q": self.tool_q})
            return ModelResponse(text="plan", tool_calls=(call,),
                                 history_items=_history(call),
                                 finish_reason="tool_calls")
        return ModelResponse(text="done",
                             history_items=({"role": "assistant", "content": "done"},))

    @staticmethod
    def format_tool_results(results: Any) -> tuple[dict[str, Any], ...]:
        return _RecordingTools.format_tool_results(results)


class _CaptureAdapter(OpenAIChatAdapter):
    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("base_url", "http://127.0.0.1:9/v1")
        kwargs.setdefault("model", "fake-model")
        kwargs.setdefault("api_key", "test-key")
        kwargs.setdefault("stream", False)
        super().__init__(**kwargs)
        self.payloads: list[dict[str, Any]] = []

    def _post(self, payload: Mapping[str, Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
        self.payloads.append(dict(payload))
        return {"choices": [{"message": {"role": "assistant", "content": "ok"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1}}


def _tool_names(payload: Mapping[str, Any]) -> list[str]:
    return [item["function"]["name"] for item in payload.get("tools", [])]


class LazyToolSchemaTests(unittest.TestCase):
    def test_schema_is_not_built_at_init_and_cached_after_first_access(self) -> None:
        with mock.patch("adapters.model.openai_chat.tool_schemas",
                        return_value=[{"type": "function",
                                       "function": {"name": "probe"}}]) as builder:
            adapter = OpenAIChatAdapter(base_url="http://127.0.0.1:9/v1",
                                        model="m", api_key="k", tool_specs=SPECS)
            self.assertEqual(builder.call_count, 0)
            self.assertEqual(adapter.tool_schema_builds, 0)
            first = adapter.tool_schemas
            self.assertEqual(builder.call_count, 1)
            second = adapter.tool_schemas
            self.assertIs(first, second)
            self.assertEqual(builder.call_count, 1)
            self.assertEqual(adapter.tool_schema_builds, 1)

    def test_set_tool_specs_invalidates_cache_and_setter_still_works(self) -> None:
        adapter = OpenAIChatAdapter(base_url="http://127.0.0.1:9/v1",
                                    model="m", api_key="k", tool_specs=SPECS)
        before = [item["function"]["name"] for item in adapter.tool_schemas]
        self.assertEqual(before, ["probe", "mutate"])
        adapter.set_tool_specs({"probe": PROBE})
        after = [item["function"]["name"] for item in adapter.tool_schemas]
        self.assertEqual(after, ["probe"])
        self.assertEqual(adapter.tool_schema_builds, 2)
        adapter.tool_schemas = [{"type": "function", "function": {"name": "manual"}}]
        self.assertEqual([item["function"]["name"] for item in adapter.tool_schemas],
                         ["manual"])
        self.assertEqual(adapter.tool_schema_builds, 2)

    def test_property_access_does_not_rebuild_in_every_request(self) -> None:
        adapter = _CaptureAdapter(tool_specs={"probe": PROBE})
        adapter.complete([{"role": "user", "content": "hi"}])
        adapter.complete([{"role": "user", "content": "hi again"}])
        self.assertEqual(adapter.tool_schema_builds, 1)
        self.assertEqual(len(adapter.payloads), 2)
        for payload in adapter.payloads:
            self.assertEqual(_tool_names(payload), ["probe"])

    def test_anthropic_adapter_inherits_lazy_schema(self) -> None:
        with mock.patch("adapters.model.openai_chat.tool_schemas",
                        return_value=[{"type": "function", "function": {
                            "name": "probe", "description": "d",
                            "parameters": {"type": "object", "properties": {}}}}]) as builder:
            adapter = AnthropicMessagesAdapter(base_url="http://127.0.0.1:9",
                                               model="claude", api_key="k",
                                               tool_specs={"probe": PROBE})
            self.assertEqual(builder.call_count, 0)
            tools = adapter._anthropic_tools()
            self.assertEqual([tool["name"] for tool in tools], ["probe"])
            self.assertEqual(builder.call_count, 1)
            adapter._anthropic_tools()
            self.assertEqual(builder.call_count, 1)


    def test_disabled_tool_requests_skip_schema_build_for_both_protocols(self) -> None:
        messages = [{"role": "user", "content": "hi"}]
        for protocol in ("openai", "anthropic"):
            adapter = (_CaptureAdapter(tool_specs=SPECS) if protocol == "openai" else
                       AnthropicMessagesAdapter(base_url="http://127.0.0.1:9",
                                                model="claude", api_key="",
                                                tool_specs=SPECS))
            for allow_calls, supports_tools, builds in (
                    (False, True, 0), (True, False, 0),
                    (True, True, 1), (True, True, 1)):
                with self.subTest(protocol=protocol, allow_calls=allow_calls,
                                  supports_tools=supports_tools):
                    with mock.patch.object(adapter, "_tools_allowed",
                                           return_value=supports_tools):
                        if protocol == "openai":
                            adapter._complete(messages, None, allow_tool_calls=allow_calls)
                            payload = adapter.payloads[-1]
                        else:
                            payload = adapter._payload(messages, None, None,
                                                       allow_tool_calls=allow_calls)
                    self.assertEqual("tools" in payload, bool(builds))
                    self.assertEqual(adapter.tool_schema_builds, builds)
                    if protocol == "openai":
                        if builds:
                            self.assertEqual(payload["tool_choice"], "auto")
                        else:
                            self.assertNotIn("tool_choice", payload)

class ToolCatalogTests(unittest.TestCase):
    def test_hidden_tools_are_not_in_schema_until_discovered_and_then_usable(self) -> None:
        catalog = ToolCatalog(TOOL_SPECS, always_exposed=("bash",))
        adapter = _CaptureAdapter(tool_specs=catalog.exposed_specs())
        adapter.complete([{"role": "user", "content": "first"}])
        first_names = _tool_names(adapter.payloads[0])
        self.assertEqual(first_names, ["bash"])
        self.assertNotIn("write_file", first_names)
        self.assertIn("write_file", catalog.hidden_names)

        found = catalog.discover("write")
        self.assertIn("write_file", found)
        catalog.apply_to_adapter(adapter)
        adapter.complete([{"role": "user", "content": "second"}])
        second_names = _tool_names(adapter.payloads[1])
        self.assertIn("write_file", second_names)
        self.assertNotIn("read_file", second_names)
        self.assertEqual(adapter.tool_schema_builds, 2)

        actions = [entry["action"] for entry in catalog.history]
        self.assertEqual(actions, ["search", "expose"])

    def test_catalog_discovery_supports_alias_then_runtime_executes_discovered_tool(self) -> None:
        catalog = ToolCatalog(SPECS, always_exposed=("probe",))
        self.assertEqual(catalog.search("check"), ("probe",))
        self.assertEqual(catalog.discover("mutate"), ("mutate",))
        self.assertIn("mutate", catalog.exposed_names)
        with self.assertRaises(KeyError):
            catalog.expose("does_not_exist")

        adapter = _CaptureAdapter(tool_specs=catalog.exposed_specs())
        adapter.complete([{"role": "user", "content": "schema"}])
        self.assertEqual(sorted(_tool_names(adapter.payloads[0])), ["mutate", "probe"])

        model = _ScriptedModel(emit_tool="mutate")
        tools = _RecordingTools()
        runtime = AgentRuntime(model, tools, [{"role": "user", "content": "start"}],
                               policy=AllowAllPolicy(), tool_specs=SPECS,
                               max_parallel_tools=2)
        result = runtime.run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(tools.executed, ["mutate"])

    def test_search_is_token_scoped_and_limitable_without_exposing(self) -> None:
        catalog = ToolCatalog(TOOL_SPECS, always_exposed=("bash",), search_limit=1)
        names = catalog.search("file")
        self.assertEqual(len(names), 1)
        self.assertEqual(catalog.exposed_names, ("bash",))
        self.assertEqual(catalog.search(""), ())
        self.assertEqual(catalog.search("no_such_tool_xyz"), ())


class ParallelPrefetchTests(unittest.TestCase):
    def test_parallel_prefetch_beats_serial_and_isolates_failure(self) -> None:
        def make_tasks(fail: bool = False) -> dict[str, Any]:
            tasks: dict[str, Any] = {
                "mcp": lambda: (time.sleep(0.08), "mcp-ok")[1],
                "skills": lambda: (time.sleep(0.08), "skills-ok")[1],
                "workspace": lambda: (time.sleep(0.08), "ws-ok")[1],
            }
            if fail:
                def boom() -> Any:
                    raise RuntimeError("index unavailable")
                tasks["broken"] = boom
            return tasks

        batch = ParallelPrefetcher(make_tasks()).run()
        self.assertEqual(batch.ok_names, ("mcp", "skills", "workspace"))
        self.assertEqual(batch.values["mcp"], "mcp-ok")
        self.assertLess(batch.wall_ms, batch.serial_ms * 0.8)
        self.assertLess(batch.wall_ms, 220.0)

        failed = ParallelPrefetcher(make_tasks(fail=True)).run()
        self.assertIn("broken", failed.failed)
        self.assertIn("RuntimeError", failed.failed["broken"])
        self.assertEqual(failed.value("mcp"), "mcp-ok")
        self.assertIsNone(failed.value("broken"))
        event = failed.to_event()
        self.assertEqual(len(event["tasks"]), 4)

    def test_runtime_startup_prefetch_runs_once_and_reports_event(self) -> None:
        calls: list[str] = []
        lock = threading.Lock()

        def task(name: str) -> Any:
            def run() -> str:
                with lock:
                    calls.append(name)
                time.sleep(0.05)
                return f"{name}-value"
            return run

        model = _ScriptedModel(emit_tool="probe")
        tools = _RecordingTools()
        runtime = AgentRuntime(
            model, tools, [{"role": "user", "content": "start"}],
            policy=AllowAllPolicy(), tool_specs=SPECS, max_parallel_tools=2,
            prefetch_tasks={"mcp": task("mcp"), "skills": task("skills"),
                            "broken": lambda: 1 / 0})
        seen_events: list[Any] = []
        runtime._deliver_hook = lambda event: seen_events.append(event)
        batch = runtime.run_startup_prefetch()
        self.assertIsNotNone(batch)
        self.assertTrue(any(e.kind == "startup_prefetch" for e in seen_events))
        self.assertEqual(sorted(calls), ["mcp", "skills"])
        self.assertEqual(batch.value("mcp"), "mcp-value")
        self.assertIn("broken", batch.failed)
        again = runtime.run_startup_prefetch()
        self.assertIs(batch, again)
        self.assertEqual(len(calls), 2)

        result = runtime.run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertEqual(tools.executed, ["probe"])
        prefetch_events = [e for e in seen_events if e.kind == "startup_prefetch"]
        self.assertEqual(len(prefetch_events), 1)
        self.assertTrue(prefetch_events[0].payload.get("ok"))

    def test_first_tool_latency_parallel_prefetch_beats_serial_baseline(self) -> None:
        def make_tasks() -> dict[str, Any]:
            return {
                "mcp": lambda: (time.sleep(0.08), "mcp")[1],
                "skills": lambda: (time.sleep(0.08), "skills")[1],
                "workspace": lambda: (time.sleep(0.08), "workspace")[1],
            }

        def run_once(parallel: bool) -> float:
            tasks = make_tasks()
            tools = _RecordingTools()
            model = _ScriptedModel(emit_tool="probe")
            start = time.perf_counter()
            if parallel:
                runtime = AgentRuntime(
                    model, tools, [{"role": "user", "content": "start"}],
                    policy=AllowAllPolicy(), tool_specs=SPECS,
                    max_parallel_tools=2, prefetch_tasks=tasks)
                runtime.run()
            else:
                for name in tasks:
                    tasks[name]()
                runtime = AgentRuntime(
                    model, tools, [{"role": "user", "content": "start"}],
                    policy=AllowAllPolicy(), tool_specs=SPECS, max_parallel_tools=2)
                runtime.run()
            elapsed = time.perf_counter() - start
            self.assertEqual(tools.executed, ["probe"])
            return elapsed

        serial = run_once(parallel=False)
        parallel = run_once(parallel=True)
        self.assertGreater(serial, 0.21)
        self.assertLess(parallel, serial * 0.75)

    def test_prefetch_task_validation(self) -> None:
        with self.assertRaises(TypeError):
            ParallelPrefetcher({"x": 123})  # type: ignore[dict-item]
        with self.assertRaises(ValueError):
            ParallelPrefetcher({"": lambda: 1})
        with self.assertRaises(TypeError):
            AgentRuntime(_ScriptedModel(), _RecordingTools(), [], tool_specs=SPECS,
                         prefetch_tasks=["not-a-mapping"])  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()