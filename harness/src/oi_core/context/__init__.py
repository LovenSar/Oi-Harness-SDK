"""context 功能包：提示词装配、容量估算、压缩和溢出恢复的公开入口。"""  # 概述此包提供的上下文管理能力。
from __future__ import annotations  # 把类型注解保存为字符串，推迟求值。
# 上下文压缩与用量接口
from ._core import (  # 从同一包内的 _core 模块引入实现。
    DEFAULT_AUTO_COMPACT_RATIO,  # 上下文用量触发自动压缩的默认比例。
    MAX_AUTO_COMPACT_PASSES,  # 单轮自动压缩最多执行的折叠次数。
    MICRO_COMPACT_CLEARED,  # 旧工具结果正文清除后写入的占位文本。
    MICRO_COMPACT_MIN_SAVED_TOKENS,  # 接受轻量压缩至少要净节省的 token 数。
    SUMMARY_BUDGET_RATIO,  # 按上下文窗口估算摘要字符预算时使用的比例。
    SUMMARY_PREFIX,  # 标记压缩摘要的文本前缀。
    TARGET_RATIO_FACTOR,  # 将压缩触发比例换算为单次折叠目标比例的系数。
    CompactionError,  # 上下文压缩失败时使用的异常类型。
    OverflowRecovery,  # 记录压缩失败和恢复次数，并判断是否应停止自动恢复。
    compact_messages,  # 将较早的消息折叠成摘要，保留近期消息原文。
    compact_messages_to_fit,  # 尝试压缩请求中的消息，为最小可用响应留出空间。
    maybe_auto_compact_messages,  # 依据输入占用比例判断是否触发自动压缩。
    micro_compact_messages,  # 缩减旧工具结果的内容，保留调用与结果的对应关系。
    provider_input_tokens,  # 读取模型服务报告的输入 token 数，无法取得有效值时返回 None。
    summary_engineer_evidence,  # 只投影工程师合同允许的结构化摘要证据。
    summary_budget_chars,  # 按窗口大小计算摘要的字符预算。
)  # 结束从 _core 导入的名称列表。
from .llm_compact import LlmAutoCompactor  # 大模型摘要压缩器。
# 包的公开导出
__all__ = [  # 显式声明此包的公开名称，供星号导入使用。
    "DEFAULT_AUTO_COMPACT_RATIO",  # 调用方可引用此默认值来统一自动压缩配置。
    "MAX_AUTO_COMPACT_PASSES",  # 调用方可用它了解单轮压缩最多尝试几次。
    "MICRO_COMPACT_CLEARED",  # 可用于识别轻量压缩留下的占位文本。
    "MICRO_COMPACT_MIN_SAVED_TOKENS",  # 可用作轻量压缩收益判断的默认门槛。
    "SUMMARY_BUDGET_RATIO",  # 供调用方在估算摘要预算时沿用默认比例。
    "SUMMARY_PREFIX",  # 可用于辨认历史消息中的压缩摘要。
    "TARGET_RATIO_FACTOR",  # 公开目标比例的系数，方便调用方理解压缩目标。
    "CompactionError",  # 调用方可捕获此异常并决定如何恢复。
    "OverflowRecovery",  # 调用方可跟踪恢复状态并查询是否已经熔断。
    "compact_messages",  # 需要将历史消息概括为摘要时可直接调用。
    "compact_messages_to_fit",  # 请求容量不足时可用于尝试腾出响应空间。
    "maybe_auto_compact_messages",  # 构造模型请求时可按输入占用自动决定是否压缩。
    "micro_compact_messages",  # 仅需缩减旧工具输出时可以单独调用。
    "provider_input_tokens",  # 有模型服务的用量回执时可用于替代本地估算。
    "summary_engineer_evidence",  # 从压缩摘要向工程师投影已授权结构证据。
    "summary_budget_chars",  # 生成摘要前可用它确定字符预算。
    "LlmAutoCompactor",  # 需要模型撰写摘要时注入给运行时。
]  # 结束包的公开名称声明。
