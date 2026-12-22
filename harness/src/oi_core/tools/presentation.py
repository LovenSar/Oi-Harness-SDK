"""A5 工具协议补齐：渲染层与工具执行后的上下文修正（contextModifier 等价物）。

* 渲染层：每个工具可按名字注册 ``render_call`` / ``render_result`` 方法；
  内置工具带易读摘要，自定义工具走通用兜底，渲染器异常不影响主流程。
* 上下文修正：工具结果提交后，注册的 modifier 收到只读状态视图、调用与
  结果，返回 :class:`ToolContextPatch`（追加消息/更新运行时状态）。单个
  modifier 失败被隔离并回报错误，不阻断其他 modifier 与主循环。
"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence


def _short(text: Any, limit: int = 120) -> str:
    value = str(text if text is not None else "").replace("\r", " ").replace("\n", " ")
    value = " ".join(value.split())
    return value if len(value) <= limit else value[: max(0, limit - 1)] + "…"


def _first_line(text: Any, limit: int = 100) -> str:
    value = str(text or "").strip()
    if not value:
        return ""
    return _short(value.splitlines()[0], limit)


@dataclass(frozen=True)
class ToolContextPatch:
    """工具执行后的上下文修正补丁：只追加不删除，状态更新键值对。"""

    append_messages: tuple[Mapping[str, Any], ...] = ()
    state: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        raw_messages = self.append_messages
        if raw_messages is None:
            raw_messages = ()
        if isinstance(raw_messages, (str, bytes, Mapping)):
            raise TypeError("append_messages must be a sequence of message mappings")
        messages: list[dict[str, Any]] = []
        for item in raw_messages:
            if not isinstance(item, Mapping):
                raise TypeError("append_messages entries must be mappings")
            messages.append(dict(item))
        object.__setattr__(self, "append_messages", tuple(messages))
        raw_state = self.state
        if raw_state is None:
            raw_state = {}
        if not isinstance(raw_state, Mapping):
            raise TypeError("context patch state must be a mapping")
        object.__setattr__(self, "state", dict(raw_state))

    @classmethod
    def coerce(cls, value: Any) -> "ToolContextPatch":
        if value is None:
            return cls()
        if isinstance(value, cls):
            return value
        if isinstance(value, Mapping):
            unknown = set(value) - {"append_messages", "state"}
            if unknown:
                raise TypeError(f"unknown context patch fields: {sorted(unknown)}")
            messages = value.get("append_messages") or ()
            state = value.get("state") or {}
            return cls(append_messages=messages, state=state)
        raise TypeError("context modifier must return ToolContextPatch, mapping, or None")

    def merge(self, other: "ToolContextPatch") -> "ToolContextPatch":
        merged_state = dict(self.state)
        merged_state.update(other.state)
        return ToolContextPatch(
            append_messages=self.append_messages + other.append_messages,
            state=merged_state)

    def to_dict(self) -> dict[str, Any]:
        return {
            "append_messages": [dict(item) for item in self.append_messages],
            "state": dict(self.state),
        }


@dataclass(frozen=True)
class ModifierOutcome:
    patch: ToolContextPatch
    applied: int = 0
    errors: tuple[str, ...] = ()


class ToolPresentation:
    """按工具名管理的渲染方法表与上下文修正器表（线程安全注册）。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._call_renderers: dict[str, Callable[[Any], str]] = {}
        self._result_renderers: dict[str, Callable[[Any, Any], str]] = {}
        self._renderers: dict[str, Callable[[Any, Any], str]] = {}
        self._modifiers: list[tuple[str | None, Callable[..., Any]]] = []

    # -- 渲染层 ---------------------------------------------------------
    def register_tool(self, name: str, *,
                      render_call: Callable[[Any], str] | None = None,
                      render_result: Callable[[Any, Any], str] | None = None,
                      render: Callable[[Any, Any], str] | None = None,
                      context_modifier: Callable[..., Any] | None = None) -> None:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("tool name must be a non-empty string")
        for label, fn in (("render_call", render_call),
                          ("render_result", render_result),
                          ("render", render),
                          ("context_modifier", context_modifier)):
            if fn is not None and not callable(fn):
                raise TypeError(f"{label} must be callable or None")
        renderer = render
        if renderer is not None and (render_call is not None or render_result is not None):
            raise ValueError("pass render or render_call/render_result, not both")
        with self._lock:
            if render_call is not None:
                self._call_renderers[name] = render_call
            if render_result is not None:
                self._result_renderers[name] = render_result
            if renderer is not None:
                self._renderers[name] = renderer
            if context_modifier is not None:
                self._modifiers.append((name, context_modifier))

    def register_call_renderer(self, name: str,
                               renderer: Callable[[Any], str]) -> None:
        self.register_tool(name, render_call=renderer)

    def register_result_renderer(self, name: str,
                                 renderer: Callable[[Any, Any], str]) -> None:
        self.register_tool(name, render_result=renderer)

    def renderer(self, name: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """装饰器：同一个方法同时处理调用预览与结果渲染。"""
        def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
            self.register_tool(name, render=fn)
            return fn
        return decorate

    def add_context_modifier(self, modifier: Callable[..., Any], *,
                             tool: str | None = None) -> None:
        if not callable(modifier):
            raise TypeError("context modifier must be callable")
        if tool is not None and (not isinstance(tool, str) or not tool.strip()):
            raise ValueError("tool must be a non-empty string or None")
        with self._lock:
            self._modifiers.append((tool, modifier))

    def has_renderer(self, name: str) -> bool:
        with self._lock:
            return (name in self._renderers or name in self._call_renderers
                    or name in self._result_renderers)

    def render_call(self, call: Any) -> str:
        name = getattr(call, "name", "")
        with self._lock:
            custom_call = self._call_renderers.get(name)
            single = self._renderers.get(name)
        if custom_call is not None:
            try:
                rendered = custom_call(call)
                return rendered if isinstance(rendered, str) else str(rendered)
            except Exception as exc:  # noqa: BLE001 - 渲染失败不能影响执行
                return f"{name} (render error: {type(exc).__name__}: {exc})"
        if single is not None:
            try:
                rendered = single(call, None)
                return rendered if isinstance(rendered, str) else str(rendered)
            except Exception as exc:  # noqa: BLE001
                return f"{name} (render error: {type(exc).__name__}: {exc})"
        return self._default_call(call)

    def render_result(self, call: Any, result: Any) -> str:
        name = getattr(result, "name", "") or getattr(call, "name", "")
        with self._lock:
            custom_result = self._result_renderers.get(name)
            single = self._renderers.get(name)
        if custom_result is not None:
            try:
                rendered = custom_result(call, result)
                return rendered if isinstance(rendered, str) else str(rendered)
            except Exception as exc:  # noqa: BLE001
                return f"{name} (render error: {type(exc).__name__}: {exc})"
        if single is not None:
            try:
                rendered = single(call, result)
                return rendered if isinstance(rendered, str) else str(rendered)
            except Exception as exc:  # noqa: BLE001
                return f"{name} (render error: {type(exc).__name__}: {exc})"
        return self._default_result(call, result)

    def render(self, call: Any, result: Any = None) -> str:
        if result is None:
            return self.render_call(call)
        return self.render_result(call, result)

    # -- 上下文修正 -----------------------------------------------------
    def has_context_modifiers(self, name: str | None = None) -> bool:
        with self._lock:
            if not self._modifiers:
                return False
            if name is None:
                return True
            return any(tool is None or tool == name for tool, _ in self._modifiers)

    def apply_context_modifiers(self, state: Mapping[str, Any], call: Any,
                                result: Any) -> ModifierOutcome:
        name = getattr(result, "name", "") or getattr(call, "name", "")
        with self._lock:
            modifiers = [fn for tool, fn in self._modifiers
                         if tool is None or tool == name]
        patch = ToolContextPatch()
        errors: list[str] = []
        applied = 0
        for modifier in modifiers:
            try:
                value = modifier(dict(state), call, result)
                modifier_patch = ToolContextPatch.coerce(value)
            except Exception as exc:  # noqa: BLE001 - 单个修正器失败隔离
                errors.append(f"{type(exc).__name__}: {exc}"[:300])
                continue
            patch = patch.merge(modifier_patch)
            applied += 1
        return ModifierOutcome(patch, applied, tuple(errors))

    # -- 默认渲染兜底 ---------------------------------------------------
    @staticmethod
    def _default_call(call: Any) -> str:
        name = str(getattr(call, "name", "tool"))
        arguments = getattr(call, "arguments", None) or {}
        try:
            encoded = json.dumps(arguments, ensure_ascii=False, sort_keys=True)
        except Exception:  # noqa: BLE001
            encoded = str(arguments)
        return f"{name}({_short(encoded, 100)})"

    @staticmethod
    def _default_result(call: Any, result: Any) -> str:
        name = str(getattr(result, "name", "") or getattr(call, "name", "tool"))
        status = str(getattr(result, "status", "success") or "success")
        error = str(getattr(result, "error", "") or "")
        output = getattr(result, "output", "") or ""
        if error or status in {"failed", "error", "rejected", "cancelled",
                               "not_started", "approval_required"}:
            detail = _first_line(error or output)
            return f"{name} {status}" + (f": {detail}" if detail else "")
        preview = _first_line(output)
        return f"{name} ok" + (f": {preview}" if preview else "")


def _args(call: Any) -> Mapping[str, Any]:
    value = getattr(call, "arguments", None)
    return value if isinstance(value, Mapping) else {}


def _render_bash_call(call: Any) -> str:
    command = _args(call).get("command")
    return f"$ {_short(command, 120)}" if command else "$ <bash>"


def _render_bash_result(call: Any, result: Any) -> str:
    status = getattr(result, "status", "success")
    exit_code = getattr(result, "exit_code", None)
    output = _first_line(getattr(result, "output", ""))
    if status in {"failed", "error", "rejected"} or getattr(result, "error", ""):
        detail = _first_line(getattr(result, "error", "") or output)
        return f"bash {status}" + (f": {detail}" if detail else "")
    code = f" (exit {exit_code})" if exit_code is not None else ""
    return f"bash ok{code}" + (f": {output}" if output else "")


def _render_read_call(call: Any) -> str:
    args = _args(call)
    path = args.get("path") or args.get("file_path") or args.get("paths")
    return f"Read {_short(path, 100) if path else '<file>'}"


def _render_read_files_call(call: Any) -> str:
    args = _args(call)
    paths = args.get("paths") or args.get("files") or []
    try:
        count = len(paths)
    except TypeError:
        count = 1
    return f"Read {count} file(s)"


def _render_write_call(call: Any) -> str:
    args = _args(call)
    path = args.get("path") or args.get("file_path") or "<file>"
    content = args.get("content")
    size = len(content) if isinstance(content, str) else 0
    return f"Write {_short(path, 100)} ({size} chars)"


def _render_write_result(call: Any, result: Any) -> str:
    status = getattr(result, "status", "success")
    path = _args(call).get("path") or _args(call).get("file_path") or ""
    if status in {"failed", "error", "rejected"} or getattr(result, "error", ""):
        detail = _first_line(getattr(result, "error", "") or getattr(result, "output", ""))
        return f"write_file {status}" + (f": {detail}" if detail else "")
    return f"write_file ok" + (f": {_short(path, 100)}" if path else "")


def default_presentation() -> ToolPresentation:
    """内置工具的默认渲染方法；自定义工具自动走通用兜底。"""
    presentation = ToolPresentation()
    presentation.register_tool(
        "bash", render_call=_render_bash_call, render_result=_render_bash_result)
    presentation.register_tool(
        "bash_batch", render_call=lambda call: (
            f"Batch {len(_args(call).get('commands') or [])} command(s)"),
        render_result=lambda call, result: ToolPresentation._default_result(call, result))
    presentation.register_tool("read_file", render_call=_render_read_call)
    presentation.register_tool("read_files", render_call=_render_read_files_call)
    presentation.register_tool(
        "write_file", render_call=_render_write_call, render_result=_render_write_result)
    presentation.register_tool(
        "browser", render_call=lambda call: (
            f"Browser {_args(call).get('action', 'open')} "
            f"{_short(_args(call).get('url', ''), 100)}").strip())
    presentation.register_tool(
        "mcp", render_call=lambda call: (
            f"MCP {_args(call).get('server', '')}/"
            f"{_args(call).get('tool', _args(call).get('name', ''))}").strip("/"))
    presentation.register_tool(
        "oob", render_call=lambda call: f"OOB {_args(call).get('action', 'request')}")
    presentation.register_tool(
        "send_message", render_call=lambda call: (
            f"Send -> {_short(_args(call).get('to', _args(call).get('recipient', '')), 60)}"))
    return presentation