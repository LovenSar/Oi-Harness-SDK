"""Event persistence policy: which kinds must survive a crash flush.

本模块定义关键事件清单与 ``must_flush`` 判定函数。当前由
``oi_core/engine/runtime.py``（``AgentRuntime._emit`` / ``_flush_event_buffer``）
与 ``oi_core/observability/store_events.py``（``EventLogMixin.append_events``）消费：

- 默认 ``event_batch_size == 1`` 时，所有事件仍逐条同步落盘。
- 启用事件批处理（``event_batch_size > 1``）时，``must_flush(kind)`` 返回
  ``True`` 的关键事件会先刷新待写缓冲并同步直写库（失败 fail-closed 记入
  ``_journal_error``）；其余观测流事件进入 ``_event_buffer``，按批次经
  ``append_events`` 合并提交。

关键 kind 的判定标准：**一旦丢失，终态对账或恢复结论就无法解释**——例如运行
是否结束、卡在审批还是待对账、是否降级、预算是否耗尽、检查点是否落失败。
纯观测流（模型/工具进度、答题摘要、压缩体量、警告分级）不在此列。

清单以仓库实际发射过的 kind 为准，不臆造不存在的 kind；新增终态类事件时必须
同步更新本集合。
"""
from __future__ import annotations

# 丢失后会导致对账 / 终态不可解释的事件 kind。
CRITICAL_EVENT_KINDS: frozenset[str] = frozenset({
    "run_summary",              # 运行终态汇总（状态、轮次、用量）
    "needs_reconciliation",     # 存在未知副作用，待人工对账
    "run_waiting_approval",     # 暂停等待显式审批
    "run_stopped",              # 被取消 / 时限 / 外部指令停止
    "model_fallback",           # 连接连败后切换备用模型
    "budget_exceeded",          # 请求次数或模型令牌预算耗尽
    "runtime_error",            # 未归类运行错误
    "checkpoint_failed",        # 检查点落盘失败（恢复加速丢失，需留痕）
    "approval_resumed",         # 审批通过后从原调用恢复
    "turn_limit",               # 达到轮次上限的终态标记
    # 重复失败后向模型追问方向：丢失后无法解释"为什么这次没按旧规则终止"。
    "intent_arbitration",
    # 摘要落盘失败：与 checkpoint_failed 同类，恢复加速丢失必须留痕，否则重启裁剪
    # 历史时无法解释摘要为何缺失。
    "summary_persist_failed",
    # 上下文窗口装不下导致终态 break（停止决策）：丢失后无法解释本轮为何停止。
    "context_window_exceeded",
    # 模型拒答转 BLOCKED 终态：丢失后无法解释 blocked 结果的来源与原因。
    "model_blocked",
})

# 刻意不纳入关键清单的生命周期事件：``run_started`` / ``run_finished`` /
# ``session_reset`` 在存储层与会话/运行状态变更同一事务内落库（见 message_ledger 与
# storage/reset.py），提交即持久，不经过引擎 ``_emit`` 的非关键批量缓冲；终态权威是
# ``runs.status`` / ``sessions.status`` 行本身，事件只是镜像，因此不需要强制 flush。


def must_flush(kind: str) -> bool:
    """Return True when ``kind`` is a critical event that must be durably written.

    输入事件 kind 字符串；输出布尔。前置：kind 为运行时已发射的事件名。易误解点：
    这只是持久化优先级判据，不决定事件是否发射；非关键 kind 不代表可以丢弃。
    """
    return kind in CRITICAL_EVENT_KINDS
