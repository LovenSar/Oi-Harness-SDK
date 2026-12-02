"""Spawn-safe factory for Web Chat child runtimes."""
from __future__ import annotations

from typing import Any, Mapping

from oi_core.model_capabilities import ModelCapabilities
from oi_core.tasks.process_worker_api import from_wire, tool_specs_from_wire
from ..subagent_process_runtime import build_agent_runtime
from .model import OpenAIChatAdapter


def build_worker(payload: Mapping[str, Any], private_config: Any,
                 channel: Any, cancel_event: Any) -> Any:
    """Rebuild a Web child from JSON settings and parent-owned RPC proxies."""
    if not isinstance(payload, Mapping):
        raise TypeError("web worker payload must be an object")
    if not isinstance(private_config, Mapping):
        raise TypeError("web worker private config must be an object")
    model = str(payload.get("model") or "")
    base_url = str(payload.get("base_url") or "")
    if not all((model, base_url)):
        raise ValueError("web worker launch payload is missing provider settings")
    tool_specs = tool_specs_from_wire(payload.get("tool_specs"))
    api_format = str(payload.get("api_format") or "openai")
    adapter_class = OpenAIChatAdapter
    if api_format == "anthropic":
        from .anthropic_adapter import AnthropicMessagesAdapter
        adapter_class = AnthropicMessagesAdapter
    elif api_format != "openai":
        raise ValueError(f"unsupported Web provider format: {api_format}")
    adapter = adapter_class(
        base_url=base_url,
        model=model,
        api_key=str(private_config.get("api_key") or ""),
        timeout=float(payload.get("timeout") or 180.0),
        max_attempts=int(payload.get("max_attempts") or 1),
        max_output_tokens=int(payload.get("max_output_tokens") or 4096),
        stream=False,
        reasoning_effort=(str(payload["reasoning_effort"])
                          if payload.get("reasoning_effort") else None),
        tool_specs=tool_specs,
    )
    capabilities = from_wire(payload.get("model_capabilities"))
    if capabilities is not None:
        if not isinstance(capabilities, ModelCapabilities):
            raise TypeError("web worker model capabilities are malformed")
        apply_capabilities = getattr(adapter, "apply_capabilities", None)
        if not callable(apply_capabilities):
            raise TypeError("web child adapter cannot apply model capabilities")
        apply_capabilities(capabilities)
    return build_agent_runtime(payload, channel, cancel_event, adapter)
