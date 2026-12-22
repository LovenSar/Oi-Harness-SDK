"""A4 统一依赖构造门面 RuntimeDeps。

主循环不再到处直接抓 ``model.complete_with_context`` / 压缩函数默认实现；
所有可替换依赖集中到一张 frozen 依赖表，测试可整体替换 call_model、compact
等替身，生产由 ``from_inputs`` 一次性装配默认值。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping

from ..context import (
    compact_messages_to_fit,
    maybe_auto_compact_messages,
    micro_compact_messages,
)


def _default_call_model(model: Any, cancel_event: Any = None) -> Callable[[Any, Any], Any]:
    """按现有适配器契约生成默认模型调用：有上下文入口走上下文入口。"""
    def call(messages: Any, request_context: Any = None) -> Any:
        if request_context is not None:
            contextual = getattr(model, "complete_with_context", None)
            if callable(contextual):
                return contextual(messages, request_context)
            raise TypeError("model adapter does not implement complete_with_context")
        complete_with_cancel = getattr(model, "complete_with_cancel", None)
        if callable(complete_with_cancel):
            return complete_with_cancel(messages, cancel_event)
        complete = getattr(model, "complete", None)
        if callable(complete):
            return complete(messages)
        raise TypeError("model adapter must implement complete")

    call._oi_default_model_call = True  # type: ignore[attr-defined]
    return call


@dataclass(frozen=True)
class RuntimeDeps:
    """运行时可替换依赖的单一入口；所有字段均为显式值。"""

    model: Any
    tools: Any
    call_model: Callable[[Any, Any], Any]
    micro_compact: Callable[..., Any] = micro_compact_messages
    auto_compact: Callable[..., Any] = maybe_auto_compact_messages
    compact_to_fit: Callable[..., Any] = compact_messages_to_fit
    hooks: Any = None
    uuid_factory: Callable[[], str] | None = None
    prefetch_tasks: Mapping[str, Callable[[], Any]] | None = None
    capabilities: Any = None
    model_capabilities: Any = None
    cancel_event: Any = None
    micro_compact_is_default: bool = field(init=False, default=True)
    uses_default_call_model: bool = field(init=False, default=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "micro_compact_is_default",
                           self.micro_compact is micro_compact_messages)
        object.__setattr__(self, "uses_default_call_model",
                           bool(getattr(self.call_model, "_oi_default_model_call", False)))
        if self.model is None:
            raise TypeError("RuntimeDeps.model is required")
        if self.tools is None:
            raise TypeError("RuntimeDeps.tools is required")
        for field_name in ("call_model", "micro_compact", "auto_compact",
                           "compact_to_fit"):
            if not callable(getattr(self, field_name)):
                raise TypeError(f"RuntimeDeps.{field_name} must be callable")
        if self.uuid_factory is not None and not callable(self.uuid_factory):
            raise TypeError("RuntimeDeps.uuid_factory must be callable or None")

    @classmethod
    def from_inputs(cls, model: Any, tools: Any, *, call_model: Any = None,
                    micro_compact: Any = None, auto_compact: Any = None,
                    compact_to_fit: Any = None, hooks: Any = None,
                    uuid_factory: Callable[[], str] | None = None,
                    prefetch_tasks: Mapping[str, Callable[[], Any]] | None = None,
                    capabilities: Any = None,
                    model_capabilities: Any = None,
                    cancel_event: Any = None) -> "RuntimeDeps":
        """一次性装配默认依赖；显式注入优先，默认实现只在这里出现。"""
        return cls(
            model=model,
            tools=tools,
            call_model=(call_model if call_model is not None
                        else _default_call_model(model, cancel_event)),
            cancel_event=cancel_event,
            micro_compact=micro_compact if micro_compact is not None else micro_compact_messages,
            auto_compact=auto_compact if auto_compact is not None else maybe_auto_compact_messages,
            compact_to_fit=(compact_to_fit if compact_to_fit is not None
                            else compact_messages_to_fit),
            hooks=hooks,
            uuid_factory=uuid_factory,
            prefetch_tasks=prefetch_tasks,
            capabilities=capabilities,
            model_capabilities=model_capabilities,
        )

    def replace(self, **changes: Any) -> "RuntimeDeps":
        return replace(self, **changes)

    def with_model(self, model: Any) -> "RuntimeDeps":
        """Return a deps view bound to a new active model.

        The default call_model closes over the model passed at assembly time;
        fallback switches must rebind it so requests actually reach the new
        adapter. Injected call_model stubs are kept verbatim.
        """
        if model is self.model:
            return self
        if not self.uses_default_call_model:
            return self.replace(model=model)
        return self.replace(
            model=model,
            call_model=_default_call_model(model, self.cancel_event))

    def bind_cancel_event(self, cancel_event: Any) -> "RuntimeDeps":
        """默认 call_model 需要绑定运行时的取消事件；注入替身原样保留。"""
        if not self.uses_default_call_model or self.cancel_event is cancel_event:
            return self
        return self.replace(
            cancel_event=cancel_event,
            call_model=_default_call_model(self.model, cancel_event))