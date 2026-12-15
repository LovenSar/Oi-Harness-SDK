"""浏览器、带外检测（OOB）与平台 MCP 工具（D25-D29）。

实现从 ``champion_agent.py`` 迁入；运行状态全部由 ``CTFToolContext`` 显式持有：

- ``browser_state``：playwright 的 ``pw`` / ``browser`` / ``page`` 字典，随一次
  运行创建，收尾由 adapter 统一关闭；
- ``oob_state``：``OobState``（interactsh 子进程句柄与原始输出文件），取消或
  收尾时终止，不再使用模块级可变全局；
- ``mcp_client``：平台 HTTP MCP 客户端实例缓存，按运行复用，调用失败后清空
  以便下次重建。

本模块不 import ``champion_agent``。工具入口统一签名::

    def run(ctx, call: Mapping[str, Any], *, cancel_event=None, deadline=None) -> str

MCP 客户端入口约定（D27）：

- 平台远端工具：``adapters.ctf.mcp_http.MCPHttpClient``（Streamable
  HTTP），工具体经本模块 :func:`mcp_invoke` 唯一调用；
- 本地 stdio CLI 服务器：``oi_core.extensions.mcp_client.MCPClient``，
  当前未接入 solver 的工具 dispatch（理由见 D28 登记），仅供后续本地工具层
  使用。两类客户端共用 ``initialize / list_tools / call_tool`` 协议面。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

OOB_DOMAIN_RE = re.compile(
    r"\b[a-z0-9]{6,32}\.oast\.[a-z]+(?:\.[a-z]+)?\b", re.I)
OOB_DEFAULT_BINARY = "/usr/local/bin/interactsh-client"

# MCP 远端工具明确拒绝请求的回执标记：请求未产生不确定副作用，运行可继续。
MCP_REJECTION_MARKERS = (
    "mcp tool failed", "error calling tool", "instance_not_found",
    "challenge_not_found", "tool_not_found")


# ── 浏览器 ──────────────────────────────────────────────────────────────

def close_browser_state(state: Any) -> None:
    """关闭 playwright 句柄并把状态标记为不可用；空状态直接返回。"""
    if not state:
        return
    snapshot = dict(state)
    state.clear()
    state["page"] = False
    for key, method in (("browser", "close"), ("pw", "stop")):
        resource = snapshot.get(key)
        if resource:
            try:
                getattr(resource, method)()
            except Exception:
                pass


def browser_on_state(state: dict[str, Any], action: str, url: str | None = None,
                     selector: str | None = None, value: str | None = None,
                     script: str | None = None) -> str:
    """在给定浏览器状态上执行一次浏览器动作；状态由调用方持有。"""
    try:
        from playwright.sync_api import sync_playwright
    except Exception:
        return "Browser unavailable. Use curl/ffuf."
    if state.get("page") is None:
        try:
            state["pw"] = sync_playwright().start()
            state["browser"] = state["pw"].chromium.launch(
                headless=True, args=["--no-sandbox"])
            state["page"] = state["browser"].new_page()
        except Exception:
            close_browser_state(state)
    if state["page"] is False:
        return "Browser unavailable. Use curl/ffuf."
    page = state["page"]
    try:
        if action == "navigate":
            result = page.goto(url, timeout=20000, wait_until="domcontentloaded")
            try:
                page.wait_for_load_state("networkidle", timeout=5000)
            except Exception:
                pass
            return f"[{result.status if result else '?'}] {page.url}\n{page.content()[:20000]}"
        if action == "text":
            return (page.inner_text("body") or "")[:15000]
        if action == "click":
            page.click(selector, timeout=8000)
            return f"Clicked {selector}. URL now {page.url}\n{page.content()[:8000]}"
        if action == "fill":
            page.fill(selector, value, timeout=8000)
            return f"Filled {value!r}."
        if action == "eval":
            return str(page.evaluate(script))[:15000]
        return "Unknown action."
    except Exception as exc:
        return f"Browser error: {exc}"


# ── 带外检测（OOB）───────────────────────────────────────────────────────

@dataclass
class OobState:
    """一次运行的 interactsh 子进程状态；``proc`` 为 Popen / False / None。"""

    proc: Any = None
    raw_path: Path | None = None


def start_oob_state(state: OobState, *, binary: str = OOB_DEFAULT_BINARY,
                    environ: Mapping[str, str] | None = None,
                    raw_path: Any = None, disable: bool = False) -> None:
    """启动 interactsh 带外客户端；不可用（无二进制 / 被禁用）时优雅降级。"""
    env = environ if environ is not None else os.environ
    if state.proc is not None or disable or env.get("OOB_DISABLE"):
        return
    if not Path(binary).exists():
        state.proc = False
        return
    raw = Path(raw_path) if raw_path else Path(tempfile.gettempdir()) / "oob_raw.txt"
    state.raw_path = raw
    try:
        raw.write_text("", encoding="utf-8")
        with open(raw, "a") as fh:
            state.proc = subprocess.Popen(
                [binary, "-json"], stdout=fh, stderr=subprocess.STDOUT,
                start_new_session=True)
    except Exception:
        state.proc = False


def oob_on_state(state: OobState, action: str = "poll") -> str:
    """读取最近的带外交互记录；未启动时返回降级提示。"""
    if not state.proc:
        return ("OOB unavailable (no interactsh or outbound blocked). "
                "Use time-based detection.")
    raw = state.raw_path
    if raw is None or not raw.exists():
        return "(no OOB output yet)"
    with raw.open("rb") as stream:
        stream.seek(max(0, raw.stat().st_size - 16000))
        text = stream.read(16000).decode("utf-8", "replace")
    if action == "domain":
        match = OOB_DOMAIN_RE.search(text)
        return (match.group(0) if match
                else "No OOB domain yet — client registering. Retry in ~10s.")
    return text[-3000:] or "(no interactions yet)"


def stop_oob_state(state: OobState, *, timeout: float = 3.0) -> None:
    """终止 interactsh 子进程；已退出或不可用时直接复位状态。"""
    proc = state.proc
    if proc is None or proc is False:
        state.proc = None
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass
    state.proc = None


# ── 平台 MCP ────────────────────────────────────────────────────────────

def _platform_endpoint(task: Mapping[str, Any] | None,
                       environ: Mapping[str, str]) -> tuple[str, str]:
    token = environ.get("CTFY_TOKEN", "")
    base = (environ.get("CTFY_PLATFORM_URL")
            or str((task or {}).get("platform_url") or "")).rstrip("/")
    return token, base


def build_http_client(base: str, token: str,
                      factory: Callable[..., Any] | None = None) -> Any:
    """构造平台 HTTP MCP 客户端；``factory`` 供测试注入假客户端。"""
    if factory is not None:
        return factory(base + "/api/v1/mcp/", token=token)
    from adapters.ctf.mcp_http import MCPHttpClient
    return MCPHttpClient(base + "/api/v1/mcp/", token=token)


def mcp_invoke(name: str, arguments: Any = None, *,
               task: Mapping[str, Any] | None = None, worker: bool = False,
               redact: Callable[[Any], Any] | None = None, client: Any = None,
               client_factory: Callable[..., Any] | None = None,
               environ: Mapping[str, str] | None = None,
               action: str = "call",
               servers: Mapping[str, Any] | None = None) -> tuple[str, Any]:
    """调用平台 MCP 工具或列出远端工具；返回 (回执文本, 复用客户端)。

    调用失败时返回 ``client=None``，由调用方清空缓存以便下次重建。
    """
    env = environ if environ is not None else os.environ
    redact_fn = redact or (lambda value: value)
    if worker:
        return ("Error: mcp is disabled in router worker mode; "
                "use bash/read_file and record_answer."), client
    if action != "list":
        if not isinstance(name, str) or not name.strip():
            return "Error: mcp needs a tool name", client
        if arguments is None:
            arguments = {}
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments.strip() else {}
            except ValueError:
                return "Error: mcp arguments must be a JSON object", client
        if not isinstance(arguments, dict):
            return "Error: mcp arguments must be an object", client
    token, base = _platform_endpoint(task, env)
    if not token or not base:
        return ("Error: MCP unavailable (CTFY_TOKEN or CTFY_PLATFORM_URL "
                "missing)"), client
    try:
        if client is None:
            client = build_http_client(base, token, client_factory)
            client.initialize()
        if action == "list":
            tools = client.list_tools()
            from oi_core.extensions.mcp_naming import project_tool_list
            from adapters.ctf.ctf_tools.registry import mcp_route_table
            server = str(getattr(client, "server_name", "") or "")
            state = getattr(client, "connection_state", None)
            names = [str(tool.get("name") or "") for tool in tools
                     if isinstance(tool, dict)]
            routes = mcp_route_table(server, state, names)
            visible = project_tool_list(tools, server=server, state=state)
            if server and not routes:
                visible = []
            return json.dumps(visible, ensure_ascii=False)[:20000], client
        from oi_core.extensions.mcp_naming import dispatch_tool
        routed = dispatch_tool(name, arguments, client, servers=servers)
        if isinstance(routed, str):
            return routed[:20000], client
        result = routed
        from adapters.ctf.mcp_http import MCPHttpClient
        if result.get("isError"):
            return ("Error: MCP tool failed: "
                    + MCPHttpClient.tool_text(result)[:1000]), client
        text = MCPHttpClient.tool_text(result)
        return (text or json.dumps(result, ensure_ascii=False))[:20000], client
    except Exception as exc:
        return "Error: MCP call failed: " + redact_fn(str(exc))[:300], None


# ── 注册表工具入口（ctx 驱动）─────────────────────────────────────────────

def _worker_flag(ctx: Any) -> bool:
    worker = getattr(ctx.services, "worker_mode", None)
    return bool(worker()) if callable(worker) else False


def _cancelled(cancel_event: Any) -> bool:
    return cancel_event is not None and cancel_event.is_set()


def browser_tool(ctx: Any, call: Mapping[str, Any], *,
                 cancel_event: Any = None, deadline: Any = None) -> str:
    if _cancelled(cancel_event):
        return "[CANCELLED]"
    state = ctx.browser_state if ctx.browser_state is not None else {}
    return browser_on_state(
        state, call.get("action", "navigate"), url=call.get("url"),
        selector=call.get("selector"), value=call.get("value"),
        script=call.get("script"))


def oob_tool(ctx: Any, call: Mapping[str, Any], *,
             cancel_event: Any = None, deadline: Any = None) -> str:
    if _cancelled(cancel_event):
        return "[CANCELLED]"
    state = getattr(ctx, "oob_state", None)
    if state is None:
        return ("OOB unavailable (no interactsh or outbound blocked). "
                "Use time-based detection.")
    return oob_on_state(state, call.get("action", "poll"))


def mcp_tool(ctx: Any, call: Mapping[str, Any], *,
             cancel_event: Any = None, deadline: Any = None) -> str:
    if _cancelled(cancel_event):
        return "[CANCELLED]"
    svc = ctx.services
    action = call.get("action") or ("list" if call.get("list") else "call")
    text, client = mcp_invoke(
        call.get("name", ""), call.get("arguments") or {},
        task=ctx.task, worker=_worker_flag(ctx), redact=svc.redact,
        client=getattr(ctx, "mcp_client", None),
        client_factory=getattr(svc, "mcp_client_factory", None),
        action=action,
        servers=getattr(ctx, "mcp_servers", None))
    ctx.mcp_client = client
    return text


# ── 结果分类钩子（D08）───────────────────────────────────────────────────

def _is_navigation_failed(call: Any, text: str) -> bool:
    """导航/正文抓取失败未到达目标，视为已知前置失败。"""
    action = str(call.arguments.get("action") or "navigate")
    return action in {"navigate", "text"} and str(text).startswith("Browser error:")


def browser_classify(call: Any, raw: str, adapter: Any) -> Any:
    """浏览器绑定的分类规则：交回 adapter 通用规则并叠加导航失败判定。"""
    return adapter.classify_with_binding(
        call, raw, extra_preflight=_is_navigation_failed(call, raw))


def mcp_classify(call: Any, raw: str, adapter: Any) -> Any:
    """MCP 绑定的分类规则：远端明确拒绝的回执不算不确定副作用。"""
    lowered = str(raw).lower()
    extra = tuple(marker for marker in MCP_REJECTION_MARKERS if marker in lowered)
    return adapter.classify_with_binding(call, raw, extra_markers=extra)
