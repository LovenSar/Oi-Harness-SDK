"""A4 RuntimeDeps 统一依赖门面：注入替身替换与无绕过默认构造检查。"""
from __future__ import annotations

import re
import unittest
from pathlib import Path
from typing import Any, Mapping, Sequence

from oi_core.context import (
    compact_messages_to_fit,
    maybe_auto_compact_messages,
    micro_compact_messages,
)
from oi_core.contracts import ModelResponse, RunStatus
from oi_core.engine import AgentRuntime, RuntimeDeps, RuntimeHooks
from oi_core.policy import AllowAllPolicy
from oi_core.tools import TOOL_SPECS


class _Model:
    def __init__(self, *, raise_on_call: bool = False) -> None:
        self.calls: list[str] = []
        self.raise_on_call = raise_on_call

    def complete(self, messages: Sequence[Mapping[str, Any]]) -> ModelResponse:
        self.calls.append("complete")
        if self.raise_on_call:
            raise AssertionError("direct model call bypassed RuntimeDeps")
        return ModelResponse(text="done", history_items=(
            {"role": "assistant", "content": "done"},))

    def complete_with_context(self, messages: Any, request_context: Any) -> ModelResponse:
        self.calls.append("complete_with_context")
        if self.raise_on_call:
            raise AssertionError("direct contextual call bypassed RuntimeDeps")
        return self.complete(messages)

    def complete_with_cancel(self, messages: Any, cancel_event: Any) -> ModelResponse:
        self.calls.append("complete_with_cancel")
        if self.raise_on_call:
            raise AssertionError("direct cancel call bypassed RuntimeDeps")
        return self.complete(messages)


class _Tools:
    def __init__(self) -> None:
        self.executed: list[str] = []

    def execute(self, call: Any) -> str:
        self.executed.append(call.name)
        return "ok"

    @staticmethod
    def format_tool_results(results: Any) -> tuple[dict[str, Any], ...]:
        return ()


class RuntimeDepsTests(unittest.TestCase):
    def test_from_inputs_assembles_defaults_and_replace_keeps_frozen(self) -> None:
        model, tools = _Model(), _Tools()
        deps = RuntimeDeps.from_inputs(model, tools)
        self.assertIs(deps.model, model)
        self.assertIs(deps.tools, tools)
        self.assertIs(deps.micro_compact, micro_compact_messages)
        self.assertIs(deps.auto_compact, maybe_auto_compact_messages)
        self.assertIs(deps.compact_to_fit, compact_messages_to_fit)
        self.assertTrue(deps.micro_compact_is_default)
        self.assertEqual(deps.call_model([{"role": "user", "content": "hi"}], None).text,
                         "done")
        self.assertIn("complete_with_cancel", model.calls)

        replaced = deps.replace(call_model=lambda messages, ctx: ModelResponse(
            text="replaced", history_items=({"role": "assistant", "content": "replaced"},)))
        self.assertEqual(deps.call_model([], None).text, "done")
        self.assertEqual(replaced.call_model([], None).text, "replaced")
        self.assertIsNot(deps, replaced)

    def test_invalid_deps_rejected(self) -> None:
        with self.assertRaises(TypeError):
            RuntimeDeps.from_inputs(None, _Tools())
        with self.assertRaises(TypeError):
            RuntimeDeps.from_inputs(_Model(), None)
        with self.assertRaises(TypeError):
            RuntimeDeps(model=_Model(), tools=_Tools(), call_model=None)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            RuntimeDeps.from_inputs(_Model(), _Tools(), micro_compact="not-callable")
        with self.assertRaises(TypeError):
            AgentRuntime.from_deps("not-deps", [])  # type: ignore[arg-type]

    def test_runtime_uses_injected_call_model_and_compact_substitutes(self) -> None:
        model = _Model(raise_on_call=True)
        tools = _Tools()
        called: list[Any] = []

        def fake_call_model(messages: Any, context: Any = None) -> ModelResponse:
            called.append((messages, context))
            return ModelResponse(text="from-deps", history_items=(
                {"role": "assistant", "content": "from-deps"},))

        micro_calls: list[tuple[Any, dict[str, Any]]] = []

        def fake_micro(messages: Any, **kwargs: Any) -> tuple[Any, bool, dict[str, Any]]:
            micro_calls.append((messages, kwargs))
            return messages, True, {"replaced": True}

        hooks = RuntimeHooks()
        prefetch = {"skills": lambda: "ready"}
        deps = RuntimeDeps.from_inputs(
            model, tools, call_model=fake_call_model,
            micro_compact=fake_micro,
            auto_compact=lambda messages, **kwargs: (messages, False, None),
            compact_to_fit=lambda messages, **kwargs: (messages, False, None),
            hooks=hooks, prefetch_tasks=prefetch)
        runtime = AgentRuntime.from_deps(
            deps, [{"role": "user", "content": "hello"}],
            policy=AllowAllPolicy(), tool_specs=TOOL_SPECS)
        self.assertIs(runtime.deps, deps)
        self.assertIs(runtime.hooks, hooks)
        self.assertIs(runtime._micro_compact, fake_micro)
        self.assertFalse(runtime._micro_compact_is_default)
        self.assertIs(runtime._auto_compact, deps.auto_compact)
        self.assertIs(runtime._compact_to_fit, deps.compact_to_fit)

        result = runtime.run()
        self.assertEqual(result.status, RunStatus.COMPLETED)
        self.assertGreaterEqual(len(called), 1)
        self.assertEqual(model.calls, [])
        self.assertEqual(runtime.prefetch_results.value("skills"), "ready")

        runtime._micro_compact_min_tokens = None
        runtime._micro_compact_idle_secs = None
        runtime._micro_compact_min_chars = 1
        messages = [{"role": "assistant", "content": "old"},
                    {"role": "user", "content": "x" * 50}]
        compacted, flag, meta = runtime._apply_micro_compact(messages)
        self.assertEqual(compacted, messages)
        self.assertTrue(flag)
        self.assertEqual(meta, {"replaced": True})
        self.assertEqual(len(micro_calls), 1)

    def test_no_engine_file_bypasses_deps_for_default_compactors(self) -> None:
        engine_dir = Path(__file__).resolve().parents[2] / "src" / "oi_core" / "engine"
        offenders: list[str] = []
        pattern = re.compile(
            r"\b(micro_compact_messages|maybe_auto_compact_messages|compact_messages_to_fit)\s*\(")
        for path in sorted(engine_dir.glob("*.py")):
            if path.name == "deps.py":
                continue
            text = path.read_text(encoding="utf-8")
            for match in pattern.finditer(text):
                line_no = text.count("\n", 0, match.start()) + 1
                offenders.append(f"{path.name}:{line_no}:{match.group(0)}")
        self.assertEqual(offenders, [], "默认压缩依赖只能由 RuntimeDeps 装配")
        loop_text = (engine_dir / "loop.py").read_text(encoding="utf-8")
        self.assertNotIn("self.model.complete_with_context", loop_text)


if __name__ == "__main__":
    unittest.main()