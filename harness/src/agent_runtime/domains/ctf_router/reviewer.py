"""CTF periodic global reviewer.

The commander plans per-challenge scheduling on a short interval; the reviewer
audits the whole board and the shared memory on a slow one.  It never executes:
the supervisor validates every decision against the action table and applies
only the actions deterministic code owns.  Advisory actions are recorded, not
applied, so a model opinion cannot silently rewrite the schedule.
"""
from __future__ import annotations

from dataclasses import replace

from agent_runtime.orchestration import (
    Advice, Commander as GenericCommander,
    CommanderConfig as GenericCommanderConfig, CommanderError,
    parse_advice as parse_generic_advice,
)

_ACTIONS = {
    "reverify_fact":
        "把某条结论类 fact 降级为 reverify。目标写 fact_id。仅当它"
        "缺少证据支撑、已被同题新事实推翻、或来自旧 epoch 从未复核时使用。",
    "reprioritize":
        "建议调整某题优先级。目标写 challenge_code。只记录建议，由调度规则执行。",
    "handoff_suggest":
        "建议换 worker 或换假设。目标写 challenge_code。只记录建议。",
    "park_suggest":
        "建议暂时放弃某题。目标写 challenge_code。只记录建议。",
    "noop":
        "没有值得改的地方。目标写 global。",
}

# Actions the supervisor records but never applies on its own.  Keeping them
# separate from the executable set is what makes "advisor, not executor" a
# checkable property rather than a promise in the prompt.
ADVISORY_ACTIONS = frozenset(
    {"reprioritize", "handoff_suggest", "park_suggest", "noop"})
EXECUTABLE_ACTIONS = frozenset({"reverify_fact"})
REVIEWER_ACTIONS = frozenset(_ACTIONS)

_ROLE = """你是 CTF 运行中的全局审查员（Reviewer）。你只做两件事：审计共享记忆里的\
结论是否仍然站得住，以及指出全局优先级的问题。你不指挥 worker、不分配实例槽位、\
不提交 flag、不关闭题目，也不改已解出状态。

规则：
1. 只审非 flag 结论。flag_correct 是平台回执，你无权质疑，也不要对它输出动作。
2. 结论类 fact 满足任一条就建议 reverify_fact：statement 是绝对判断但没有证据引用；\
它描述的观察已被同一题的新事实推翻；它来自旧 epoch 且从未复核。
3. 每个对象最多一条决策；没有把握就不输出，保持现状。
4. reprioritize / handoff_suggest / park_suggest 只是建议，不会立即改变执行，\
可以放心给出理由。
5. 你看到的 brief 是有界摘要，看不到完整 trace；不确定时选 noop。"""

ReviewerAdvice = Advice


class ReviewerConfig(GenericCommanderConfig):
    """Read reviewer settings, preferring an independent reviewer profile."""

    @classmethod
    def from_env(cls) -> GenericCommanderConfig | None:
        # A reviewer shares the research/solver fallbacks but gets its own
        # prefix, so an operator can point it at a different (stronger) model
        # and a separate token budget without touching the solver keys.
        return GenericCommanderConfig.from_env(
            prefix="CTF_REVIEWER",
            fallbacks=("LLM_PRIMARY", "LLM_FALLBACK", "LLM", "OPENAI"))


class Reviewer(GenericCommander):
    """Generic commander with the reviewer action table and role prompt."""

    def __init__(self, config: GenericCommanderConfig, session_id: str = "",
                 *, timeout: float = 30.0):
        # A global audit is a background task: it must never hold the tick
        # longer than a `tick` itself can tolerate.  Shrinking the shared
        # timeout keeps a hung endpoint from stretching the loop.
        if timeout and float(timeout) > 0:
            config = replace(config, timeout=min(float(timeout), config.timeout))
        super().__init__(
            config, actions=_ACTIONS, role=_ROLE,
            id_field="target", session_id=session_id)


def parse_advice(text: str) -> Advice:
    """Parse a reviewer response using the shared bounds."""
    return parse_generic_advice(
        text, allowed_actions=REVIEWER_ACTIONS, id_field="target")


__all__ = [
    "ADVISORY_ACTIONS", "EXECUTABLE_ACTIONS", "REVIEWER_ACTIONS",
    "CommanderError", "Reviewer", "ReviewerAdvice", "ReviewerConfig",
    "parse_advice",
]
