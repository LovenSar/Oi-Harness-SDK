"""CTF application of the generic commander.

The generic orchestration layer owns the endpoint, prompting, response
parsing, and bounds.  This module supplies the CTF action vocabulary and the
field that identifies a challenge; it adds no transport or parsing logic.
"""
from __future__ import annotations

from oi_core.orchestration import (
    Advice, Commander as GenericCommander,
    CommanderConfig as GenericCommanderConfig, CommanderError,
    parse_advice as parse_generic_advice,
)

COMMANDER_ACTIONS = frozenset({"continue", "extend", "handoff", "park"})
RULE_OWNED_ACTIONS = frozenset({"close", "verify", "assign", "escalate"})

_CTF_ACTIONS = {
    "continue": "保持当前 worker 和假设，继续解题。",
    "extend": "给该题增加一次预算，仅当进展为正且从未延长过。",
    "handoff": "换一个 worker 或假设，需要给出原因。",
    "park": "暂时放弃该题，等待全局复盘。",
}

_CTF_ROLE = """你是 CTF 比赛的调度指挥官。你只制定“在剩余时间内拿最多分”的计划，\
具体执行交给 Router 和 Worker。你只能看到有界战场简报，不能调用工具、不能提交 flag、\
不能关闭题目。

close 和 verify 由平台回执和规则引擎决定，你不能使用。
每个 challenge_code 最多给一条决策；没有把握的题不要输出，保持规则结果。

调度原则：
0. 简报里 operator_directives 是操作员（控制台前的人）的指令，优先级高于你\
自己的调度判断：先满足它明确提出的要求，再按下面的原则取舍；两者冲突时以操作员\
为准，并在 thought 里说明你是怎么满足它的。
1. 简报中的 active_slots 是当前远程实例上限，优先给必须在线交互的 Web 和远程题。reverse、pwn、crypto、\
forensics、misc 只要附件足够就先本地离线分析，不占实例槽位。
2. 简报中的 max_workers 是本地 Worker 总数。按该值安排 Worker 产出；没有远程槽位时让空闲 Worker 侦察未完成题，优先覆盖\
尚未被侦察的题；题目少于 Worker 时，允许同一题从不同角度并行侦察。
3. 本地题出现高置信度 flag 时，可以抢占长时间没有进展的在线 solver 的槽位提交；\
不要抢占最近有进展、已有待提交 flag 或正在提交的 worker。
4. 某题持续一段时间无解且平台解题数明显偏多时，除非知识库或题卡里有相似案例\
可以迁移，否则降低优先级或 park，把时间留给更可能得分的题。
5. 已解出的题会自动写入知识库题卡；判断新题时优先参考相似题卡和可迁移方法。"""

CommanderAdvice = Advice


class CommanderConfig(GenericCommanderConfig):
    """Read CTF commander settings, falling back to the shared LLM config."""

    @classmethod
    def from_env(cls) -> GenericCommanderConfig | None:
        # 指挥官优先走独立的主/备端点，避免与 worker 共用 MiniMax 配额被 429。
        return GenericCommanderConfig.from_env(
            prefix="CTF_COMMANDER",
            fallbacks=("LLM_PRIMARY", "LLM_FALLBACK", "LLM", "OPENAI"))


class Commander(GenericCommander):
    """Generic commander with the CTF action table and challenge target field."""

    def __init__(self, config: GenericCommanderConfig, session_id: str = ""):
        super().__init__(
            config, actions=_CTF_ACTIONS, role=_CTF_ROLE,
            id_field="challenge_code", session_id=session_id)


def parse_advice(text: str) -> Advice:
    """Parse a CTF commander response using the shared bounds."""
    return parse_generic_advice(
        text, allowed_actions=COMMANDER_ACTIONS, id_field="challenge_code")


__all__ = [
    "COMMANDER_ACTIONS", "RULE_OWNED_ACTIONS", "Commander", "CommanderAdvice",
    "CommanderConfig", "CommanderError", "parse_advice",
]
