"""CTF 运行级显式上下文：工作目录、任务、黑板、预算与领域服务。

字段与 A07 盘点的模块级全局状态一一对应；领域服务全部以显式
callable/类/值注入，adapter 不再回退访问 ``champion_agent`` 模块命名空间。

本模块只定义结构，不持有运行时单例，也不 import ``champion_agent``。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping


@dataclass(frozen=True)
class RunLimits:
    """一次运行的预算与模型上限，构造时已按任务解析完成。"""

    max_turns: int
    model_token_limit: int | None
    context_window_limit: int
    llm_max_tokens: int
    llm_retries: int


@dataclass
class DomainServices:
    """领域服务：日志、脱敏、模型、策略、记账与引擎装配所需的显式引用。

    工具实现不在此列；工具经 ``CTFToolContext.registry`` 按名字绑定。
    """

    # 日志与脱敏
    log: Callable[[str], None]
    redact: Callable[[Any], Any]
    # 模型与回复解析
    llm: Callable[..., Any]
    parse_tool_calls: Callable[[str], list]
    last_reasoning: Any
    begin_model_usage: Callable[[], None]
    end_model_usage: Callable[[], None]
    usage_snapshot: Callable[[], Mapping[str, Any]]
    retryable_llm_error: Callable[[str], bool]
    # 策略、记账与提交侧
    should_replan: Callable[..., Any]
    run_planner: Callable[..., Any]
    pick_technique: Callable[..., Any]
    record_trial: Callable[..., Any]
    signal: Callable[[dict, str, str], float]
    harvest: Callable[[dict, str], None]
    restore_submissions: Callable[..., None]
    publish_candidate: Callable[..., Any]
    submission_text: Callable[[Mapping[str, Any]], Any]
    submit_flag: Callable[..., Any]
    # 引擎与日志簿装配类
    model_adapter_cls: Any
    runtime_cls: Any
    policy_cls: Any
    journal_cls: Any
    journal_error: Any
    session_metadata: Callable[[Mapping[str, Any]], dict[str, Any]]
    task_status: Callable[[str], str]
    # 可选装配项：缺省时调用方按 None 分支处理
    fallback_model: Any = None
    fallback_threshold: int = 3
    compact_messages: Any = None
    planner_message: Any = None
    has_planner_message: Any = None
    estimate_tokens: Any = None
    spill_output: Any = None
    format_reminder: Any = None
    format_reminder_hard: Any = None
    trial_re: Any = None
    worker_mode: Any = None


@dataclass
class CTFToolContext:
    """传给 adapter、executor 与工具绑定的显式运行上下文。"""

    work_dir: Path
    task: Mapping[str, Any]
    blackboard: Any
    browser_state: Any
    cancel_event: Any
    deadline: float | None
    lease: Any
    limits: RunLimits
    services: DomainServices
    tool_specs: Mapping[str, Any]
    read_only_tools: frozenset[str]
    registry: Mapping[str, Any] = field(default_factory=dict)
    tool_history: list[str] | None = None
    # OOB（interactsh）子进程状态与平台 MCP 客户端缓存，按运行持有，
    # 收尾/取消时由工具层统一释放，不再使用模块级可变全局。
    oob_state: Any = None
    mcp_client: Any = None
