"""工具注册表：名字到 ``ToolBinding(spec, run)`` 的唯一分派入口。

绑定统一签名::

    def run(ctx, call: Mapping[str, Any], *, cancel_event=None, deadline=None) -> str

``build(ctx)`` 先装入 shell/files 等已迁入模块的默认绑定，再叠加装配层
注入的平台、浏览器、知识库等闭包绑定；构建时校验每个绑定都有可调用
实现且能在规格表中找到对应 ``ToolSpec``。本模块不 import ``champion_agent``。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from oi_core.tools import TOOL_SPECS
from adapters.ctf.tools import CTF_TOOL_SPECS


@dataclass(frozen=True)
class ToolBinding:
    """一个工具规格与其可调用实现的绑定。

    ``classify`` 为可选的结果分类钩子：签名
    ``classify(call, raw, adapter) -> ToolResult``；缺省时由 adapter 通用规则
    兜底。分类规则随工具注册，不再反向依赖 champion 私有函数。
    """

    spec: Any
    run: Callable[..., Any]
    classify: Callable[..., Any] | None = None


def default_bindings() -> dict[str, ToolBinding]:
    """已迁入本包的 shell/files/browser/knowledge 工具实现与规格直接绑定。"""
    from adapters.ctf.ctf_tools import browser, files, knowledge, shell

    return {
        "bash": ToolBinding(spec=TOOL_SPECS["bash"], run=shell.bash_tool),
        "bash_batch": ToolBinding(spec=TOOL_SPECS["bash_batch"],
                                  run=shell.bash_batch_tool),
        "read_file": ToolBinding(spec=TOOL_SPECS["read_file"],
                                 run=files.read_file_tool),
        "read_files": ToolBinding(spec=TOOL_SPECS["read_files"],
                                  run=files.read_files_tool),
        "write_file": ToolBinding(spec=TOOL_SPECS["write_file"],
                                  run=files.write_file_tool),
        "browser": ToolBinding(spec=TOOL_SPECS["browser"],
                               run=browser.browser_tool,
                               classify=browser.browser_classify),
        "oob": ToolBinding(spec=TOOL_SPECS["oob"], run=browser.oob_tool),
        "mcp": ToolBinding(spec=TOOL_SPECS["mcp"], run=browser.mcp_tool,
                           classify=browser.mcp_classify),
        "kb_search": ToolBinding(spec=CTF_TOOL_SPECS["kb_search"],
                                 run=knowledge.kb_search_tool),
        "read_case_dossier": ToolBinding(
            spec=CTF_TOOL_SPECS["read_case_dossier"],
            run=knowledge.read_case_dossier_tool),
    }


def missing_specs(registry: Mapping[str, ToolBinding],
                  tool_specs: Mapping[str, Any]) -> list[str]:
    """返回规格表中尚未绑定实现的工具名（按名排序）。"""
    return sorted(name for name in tool_specs if name not in registry)


def build(ctx: Any) -> dict[str, ToolBinding]:
    """构造名字 -> 绑定映射；校验绑定可调用且规格可解析。

    装配层额外注入的绑定（平台提交、浏览器、知识库等）通过
    ``ctx.registry`` 叠加在默认绑定之上。
    """
    bindings: dict[str, ToolBinding] = {}
    bindings.update(default_bindings())
    supplied = getattr(ctx, "registry", None) or {}
    bindings.update({str(name): binding for name, binding in supplied.items()})
    profile = getattr(ctx, "role_profile", None)
    if profile is not None:
        from oi_core.tasks.kernel import filter_tools_for_profile
        allowed = set(filter_tools_for_profile(bindings, profile))
        bindings = {name: binding for name, binding in bindings.items() if name in allowed}

    specs = getattr(ctx, "tool_specs", None) or TOOL_SPECS
    for name, binding in bindings.items():
        run = getattr(binding, "run", binding)
        if not callable(run):
            raise ValueError(f"tool {name!r} binding run is not callable")
        if name not in specs:
            raise ValueError(f"tool {name!r} has no registered spec")
    return bindings


def mcp_route_table(server: str, state: Any, tool_names) -> dict[str, tuple[str, str]]:
    """Qualified MCP routes for one Connected server.

    Names stay out of ``TOOL_SPECS``. A server that is not Connected
    contributes no routes.
    """
    from oi_core.extensions.mcp_naming import routes_for_server
    return routes_for_server(server, state, tool_names)
