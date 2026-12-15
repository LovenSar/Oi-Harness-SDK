"""D5 A2：champion trials -> RouterBoard 的事实桥。

只搬运 ``signal()`` 已确定性判定的试验，不搬运模型自评。探索期隔离由
调用方保证（champion 不读 board 结论）。桥本身绝不产出没有 evidence_ref
的结论；D1 的 ``add_fact`` 门禁是最后一道闸，这里只是不让它有机会触发。

判据映射：
    worked is True,  n >= 1              -> open_question（"这条路可行但未证 flag"）
    worked is False, n >= 2, reward <= 0 -> ruled_out（"重复失败，先排除"）
    其它（含 worked 缺失、样本不足）     -> 不搬运
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Mapping

from adapters.ctf.ctf_router.contracts import Fact

MIN_ATTEMPTS = 2
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def trial_evidence_ref(pattern: str, trial: Mapping[str, Any]) -> str:
    """evidence_ref 必须能定位到具体试验统计，不是一句"我试过了"。"""
    return (f"champion:trial:{pattern}:n={trial.get('n', 0)}"
            f":reward={trial.get('reward', 0)}:assigned={trial.get('assigned', '')}")


def trial_facts(trials: Mapping[str, Any], *, challenge_code: str,
                epoch: int = 0, source_worker: str = "champion") -> list[Fact]:
    """把 signal 判定过的 trial 转成事实；样本不足或未判定的直接跳过。"""
    facts: list[Fact] = []
    for pattern, raw in dict(trials or {}).items():
        if not isinstance(raw, Mapping):
            continue
        try:
            attempts = int(float(raw.get("n") or 0))
        except (TypeError, ValueError):
            attempts = 0
        try:
            reward = float(raw.get("reward") or 0.0)
        except (TypeError, ValueError):
            reward = 0.0
        worked = raw.get("worked")
        if worked is True and attempts >= 1:
            kind, verdict = "open_question", "worked"
        elif worked is False and attempts >= MIN_ATTEMPTS and reward <= 0:
            kind, verdict = "ruled_out", "failed repeatedly"
        else:
            continue
        base = _SLUG_RE.sub("-", str(pattern).strip().lower()).strip("-") or "pattern"
        digest = hashlib.sha1(str(pattern).encode("utf-8")).hexdigest()[:6]
        facts.append(Fact(
            fact_id=f"champion-{challenge_code}-{base[:24].strip('-')}-{digest}",
            challenge_code=challenge_code,
            kind=kind,
            statement=(f"champion 策略 {pattern!r} 在 {attempts} 次试验中 {verdict}"
                       f"（reward={reward}，signal 确定性判定）"),
            evidence_ref=trial_evidence_ref(str(pattern), raw),
            source_worker=source_worker,
            confidence=min(0.9, 0.4 + 0.1 * attempts),
            epoch=int(epoch),
        ))
    return facts


def import_trials(board: Any, trials: Mapping[str, Any], *, challenge_code: str,
                  epoch: int = 0, source_worker: str = "champion") -> list[Fact]:
    """写进 board；确定性 fact_id 保证重复收割幂等。"""
    stored = []
    for fact in trial_facts(trials, challenge_code=challenge_code,
                            epoch=epoch, source_worker=source_worker):
        stored.append(board.add_fact(fact))
    return stored
