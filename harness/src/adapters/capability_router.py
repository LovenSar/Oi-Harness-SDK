"""Capability routing for one request.

The harness serves more than one kind of task, so the entry point routes a
request to the capability set it needs before a session is bound. The tools
and the policy of a session are fixed when the session starts, so the routing
decision is made once, recorded with the session, and never re-decided under
a running model.

The decision is deterministic and carries its own reasons: a reviewer can
recompute it from the same request text and get the same plan.
"""
from __future__ import annotations

from dataclasses import dataclass
import re


CHALLENGE_ID = re.compile(r"\b[A-Z]{2,6}-\d{3,5}\b")
FLAG_TOKEN = re.compile(r"flag\{[^}]*\}", re.IGNORECASE)

CTF_MARKERS: tuple[tuple[str, str], ...] = (
    ("ctf", "ctf"),
    ("夺旗", "夺旗"),
    ("赛题", "赛题"),
    ("靶机", "靶机"),
    ("打靶", "打靶"),
    ("攻防", "攻防"),
    ("红队", "红队"),
    ("蓝队", "蓝队"),
    ("攻击链", "攻击链"),
    ("横向移动", "横向移动"),
    ("提权", "提权"),
    ("漏洞利用", "漏洞利用"),
    ("利用漏洞", "利用漏洞"),
    ("getshell", "getshell"),
    ("拿 flag", "拿flag"),
    ("提交 flag", "提交flag"),
    ("溯源", "溯源"),
    ("取证", "取证"),
    ("应急响应", "应急响应"),
)

PROGRAMMING_MARKERS: tuple[tuple[str, str], ...] = (
    ("pytest", "pytest"),
    ("unittest", "unittest"),
    ("traceback", "traceback"),
    ("重构", "重构"),
    ("单元测试", "单元测试"),
    ("测试用例", "测试用例"),
    ("类型检查", "类型检查"),
    ("mypy", "mypy"),
    ("lint", "lint"),
    ("代码审查", "代码审查"),
    ("修复 bug", "修复bug"),
    ("修复bug", "修复bug"),
    ("实现一个", "实现"),
    ("写个脚本", "写脚本"),
    ("写一个脚本", "写脚本"),
    ("编译错误", "编译错误"),
    ("语法错误", "语法错误"),
)

STRONG_WEIGHT = 3
MARKER_WEIGHT = 1


@dataclass(frozen=True)
class CapabilityPlan:
    """The capability set one request runs with."""

    domain: str
    mode: str
    confidence: str
    reasons: tuple[str, ...]

    def to_dict(self) -> dict:
        return {
            "domain": self.domain,
            "mode": self.mode,
            "confidence": self.confidence,
            "reasons": list(self.reasons),
        }


def _marker_hits(body: str, markers: tuple[tuple[str, str], ...]) -> list[str]:
    return [label for marker, label in markers if marker in body]


def route_request(text: str, *, default_domain: str = "ctf",
                  platform_configured: bool = False) -> CapabilityPlan:
    """Choose the capability set for one request.

    ``default_domain`` is used when the request carries no usable signal, so
    a caller that knows better than the text can still pin the result.
    """
    if default_domain not in {"ctf", "programming"}:
        raise ValueError("default_domain must be ctf or programming")
    body = str(text or "")
    lowered = body.lower()

    ctf_hits = _marker_hits(lowered, CTF_MARKERS)
    programming_hits = _marker_hits(lowered, PROGRAMMING_MARKERS)
    challenge = CHALLENGE_ID.search(body)
    flag = FLAG_TOKEN.search(body)

    ctf_weight = MARKER_WEIGHT * len(ctf_hits)
    programming_weight = MARKER_WEIGHT * len(programming_hits)
    if challenge is not None:
        ctf_weight += STRONG_WEIGHT
    if flag is not None:
        ctf_weight += STRONG_WEIGHT

    reasons: list[str] = []
    if challenge is not None:
        reasons.append(f"challenge-id:{challenge.group(0)}")
    if flag is not None:
        reasons.append("flag-token")
    reasons.extend(ctf_hits)
    reasons.extend(programming_hits)

    if ctf_weight >= programming_weight and ctf_weight > 0:
        domain = "ctf"
        confidence = "explicit" if (challenge is not None or flag is not None) else "detected"
    elif programming_weight > 0:
        domain = "programming"
        confidence = "detected"
    else:
        domain = default_domain
        confidence = "fallback"

    if domain == "programming":
        mode = "programming"
    else:
        mode = "ctf_router" if platform_configured else "ctf_single"
    return CapabilityPlan(domain=domain, mode=mode, confidence=confidence,
                           reasons=tuple(reasons))
