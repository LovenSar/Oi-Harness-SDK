"""Provider protocol adapters independent of any user interface.

A14 分层：OpenAI 兼容适配器是第一层，直接导入；Anthropic 适配器属于可选
第二层，首次访问 ``AnthropicMessagesAdapter`` 时才导入，减少启动期工作。
"""
from __future__ import annotations

from oi_core.lazy import LazyExports

from .openai_chat import OpenAIChatAdapter

_lazy = LazyExports(__name__)
_lazy.layer("anthropic", {
    "AnthropicMessagesAdapter": ".anthropic_messages:AnthropicMessagesAdapter",
})

__all__ = ["AnthropicMessagesAdapter", "OpenAIChatAdapter"]


def __getattr__(name: str):
    return _lazy.get(name)


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))