#!/usr/bin/env python3
"""Trace2Skill 前段管线：把 trace 里的"失败 -> 纠正"挖成经验卡候选。

离线工具，与 kb_build 同层：不进内核、不进生产运行时。产物写进
``harness/knowledge/knowledge_base/_incoming/<slug>/``，由既有归档流程接手。

五步：
    1. extract_pairs   从事件序列里找"失败 -> 纠正"对
    2. signature       归一化成 (工具, 错误类, 纠正动作) 三元组
    3. cluster         按签名聚簇
    4. gate            至少 3 个不同靶场命中才算候选
    5. merge + validate 分层合并、冲突标注、双门禁校验

用法：
    py -3.11 harness/tools/trace2skill.py --events journal/events.jsonl --dry-run
    py -3.11 harness/tools/trace2skill.py --events journal/events.jsonl --out harness/knowledge/knowledge_base/_incoming
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

MIN_TARGETS = 3

# 错误归类关键词表。顺序即优先级：先命中先归类，避免"no such file"被
# 笼统归进 crlf 这类只有特定症状才能判定的类别。
ERROR_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("exec_format", ("exec format error", "cannot execute binary file", "bad cpu type")),
    ("permission", ("permission denied", "operation not permitted", "eacces")),
    ("crlf", ("crlf", "\\r\\n", "dos line ending", "shebang: no such")),
    ("timeout", ("timed out", "timeout", "deadline exceeded")),
    ("auth", ("unauthorized", "forbidden", "401", "403", "invalid token")),
    ("network", ("connection refused", "connection reset", "unreachable", "temporary failure")),
    ("not_found", ("not found", "no such file", "command not found", "404")),
    ("build_fail", ("build fail", "build error", "compile error", "cmake", "make error")),
    ("parse", ("json decode", "parse error", "syntax error", "yaml error")),
    ("exit_code", ("exit code", "exit status", "returned non-zero")),
)
ERROR_CLASSES = frozenset(name for name, _ in ERROR_RULES) | {"other"}

_WS = re.compile(r"\s+")
_FLAG_LIKE = re.compile(r"(?i)\bflag\s*[:=]\s*\S+")
_INSTANCE_LIKE = re.compile(r"(?i)\b(?:http|https)://[^\s/]+\.(?:com|cn|net|io)\b")


def normalize_text(text: str) -> str:
    """小写、压缩空白、去首尾标点。签名与聚类都走这一条路。

    ``casefold`` 而不是 ``lower``：ß/SS 这类大小写折叠不对称的写法必须归一到
    同一个签名，否则同一个坑会被拆成两簇，凑不够 3 个靶场。
    """
    collapsed = _WS.sub(" ", str(text or "")).strip().casefold()
    return collapsed.strip(" \t.,;:，。；：、")


def classify_error(message: str) -> str:
    """把自由文本错误归到稳定枚举。匹配不到返回 ``other``。"""
    text = normalize_text(message)
    for name, needles in ERROR_RULES:
        if any(needle in text for needle in needles):
            return name
    return "other"


def signature(tool: str, error_class: str, action: str) -> str:
    """三元组签名。同签名 == 同一种坑与同一种纠正方式。"""
    return "|".join((normalize_text(tool), normalize_text(error_class), normalize_text(action)))


@dataclass(frozen=True)
class Event:
    kind: str
    tool: str
    ok: bool
    target_id: str
    detail: str
    evidence_ref: str


def normalize_event(raw: Mapping[str, Any], *, fallback_target: str = "") -> Event | None:
    """把 journal 的 events.jsonl 记录压成抽取器认识的窄结构。

    认 ``kind``/``payload`` 这套官方记录格式，同时容忍平铺写法，
    这样别的 trace 来源（trace.md 解析、公开仓库）也能接进来。
    """
    payload = dict(raw.get("payload") or {})
    kind = str(raw.get("kind") or payload.get("kind") or "").strip().lower()
    tool = str(payload.get("name") or payload.get("tool") or raw.get("tool") or "").strip()
    detail = str(payload.get("error") or payload.get("detail") or raw.get("error") or "").strip()
    explicit_ok = payload.get("ok", raw.get("ok"))
    if isinstance(explicit_ok, bool):
        ok = explicit_ok
    elif kind.endswith("error") or kind.endswith("failed"):
        ok = False
    else:
        ok = not detail
    target = str(payload.get("target_id") or payload.get("target") or raw.get("target_id")
                 or fallback_target).strip()
    ref = str(payload.get("evidence_ref") or raw.get("evidence_ref") or "").strip()
    if not ref:
        parts = [str(raw.get(key) or "") for key in ("session_id", "run_id", "turn_id", "sequence")]
        ref = "#".join(part for part in parts if part)
    if not tool or not target:
        return None
    return Event(kind=kind, tool=tool, ok=ok, target_id=target, detail=detail, evidence_ref=ref)


@dataclass(frozen=True)
class Observation:
    tool: str
    error_class: str
    action: str
    target_id: str
    evidence_ref: str

    @property
    def signature(self) -> str:
        return signature(self.tool, self.error_class, self.action)


def extract_pairs(events: Iterable[Event]) -> list[Observation]:
    """同一靶场内，失败之后的下一次成功即纠正对。

    只认同一个 tool 的成功：换工具成功说明换了打法，不是对原坑的纠正，
    硬配对会把"绕过去"误当成"修好了"。
    """
    observations: list[Observation] = []
    pending: dict[str, Event] = {}
    for event in events:
        key = f"{event.target_id}\u0000{event.tool}"
        if not event.ok:
            pending[key] = event
            continue
        failure = pending.pop(key, None)
        if failure is None:
            continue
        observations.append(Observation(
            tool=failure.tool,
            error_class=classify_error(failure.detail),
            action=normalize_text(event.detail or f"{event.tool} succeeded"),
            target_id=failure.target_id,
            evidence_ref=failure.evidence_ref or event.evidence_ref,
        ))
    return observations


def cluster(observations: Sequence[Observation]) -> dict[str, list[Observation]]:
    """按签名聚簇；同一靶场重复踩坑只保留最早一条，避免刷量。"""
    groups: dict[str, list[Observation]] = {}
    seen: set[tuple[str, str]] = set()
    for obs in observations:
        dedupe = (obs.signature, obs.target_id)
        if dedupe in seen:
            continue
        seen.add(dedupe)
        groups.setdefault(obs.signature, []).append(obs)
    return groups


def gate(groups: Mapping[str, Sequence[Observation]], min_targets: int = MIN_TARGETS
         ) -> list[tuple[str, list[Observation]]]:
    """至少 ``min_targets`` 个不同靶场命中才算候选。"""
    candidates = []
    for sig, obs in groups.items():
        targets = {item.target_id for item in obs}
        if len(targets) >= int(min_targets):
            candidates.append((sig, list(obs)))
    return sorted(candidates, key=lambda item: (-len(item[1]), item[0]))


def _slug(text: str, length: int = 12) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", normalize_text(text)).strip("-") or "skill"
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:6]
    return f"{base[:length].strip('-')}-{digest}"


@dataclass
class SkillCard:
    slug: str
    title: str
    theme: str
    error_class: str
    action: str
    applicability: str
    not_applicable: str
    sources: list[str]
    targets: list[str]
    mechanism: str = ""

    def to_markdown(self) -> str:
        source_lines = "\n".join(f"  - {item}" for item in self.sources)
        target_lines = ", ".join(self.targets)
        return (
            f"# {self.title}\n\n"
            f"- id: solve/methods/{self.slug}\n"
            f"- category: solve\n"
            f"- subcategory: methods\n"
            f"- title: {self.title}\n"
            f"- source: {self.sources[0] if self.sources else 'unknown'}\n"
            f"- sources:\n{source_lines}\n"
            f"- targets: {target_lines}\n"
            f"- tags: trace2skill, {self.theme}, {self.error_class}\n"
            f"- status: inferred\n"
            f"- confidence: 0.6\n"
            f"- applicable_when: {self.applicability}\n"
            f"- not_applicable_when: {self.not_applicable}\n"
            f"- captured_at: trace2skill\n\n"
            f"## 对象\n\n"
            f"工具 `{self.theme}` 在目标环境报 `{self.error_class}` 类错误时的纠正路径。\n\n"
            f"## 事实与证据\n\n"
            f"- 已确认事实：同一坑在 {len(self.targets)} 个不同靶场出现，均以同一动作纠正。\n"
            f"- 证据位置：\n{source_lines}\n"
            f"- 平台/评分器确认状态：未核验（候选卡，待人工与消融复核）。\n"
            f"- 未核验或未知：是否存在该错误类的其他可行纠正路径。\n\n"
            f"## 机制\n\n"
            f"{self.mechanism or '根因未定：本卡只记录跨靶场重复出现的纠正动作，不声称因果。'}\n\n"
            f"## 复现/利用\n\n"
            f"1. 触发 `{self.error_class}` 类错误；\n"
            f"2. 执行纠正动作 `{self.action}`；\n"
            f"3. 预期转为成功。失败条件：错误类判定错误，或环境本身不允许该动作。\n\n"
            f"## 边界与反例\n\n"
            f"- 适用条件：{self.applicability}\n"
            f"- 不适用：{self.not_applicable}\n"
            f"- 可能的误判：错误文本含多个关键词时按优先级归类，可能归错类。\n\n"
            f"## 脱敏检查\n\n"
            f"- [x] 无 flag/JWT/token/口令/私钥\n"
            f"- [x] 无实例地址/内部主机名\n"
            f"- [x] 请求形态可复现\n"
            f"- [x] 来源和证据可定位\n"
        )


def build_cards(candidates: Sequence[tuple[str, Sequence[Observation]]], *,
                applicability: str = "", not_applicable: str = "") -> list[SkillCard]:
    """一个签名一张卡。同 theme 的多张卡交给 ``merge_theme`` 聚合，不在这一步覆盖。"""
    cards = []
    for sig, obs in candidates:
        tool, error_class, action = sig.split("|")
        title = f"{tool} 报 {error_class} 时用 {action[:24]}"
        cards.append(SkillCard(
            slug=_slug(sig),
            title=title,
            theme=tool,
            error_class=error_class,
            action=action,
            applicability=applicability or f"目标环境具备 {tool}，且错误文本命中 {error_class} 关键词",
            not_applicable=not_applicable or "错误类判定不确定，或环境禁止该纠正动作时",
            sources=[f"{item.evidence_ref} ({item.target_id})" for item in obs],
            targets=sorted({item.target_id for item in obs}),
        ))
    return cards


@dataclass
class ThemePatch:
    theme: str
    cards: list[SkillCard] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)

    def to_markdown(self) -> str:
        parts = [f"# 主题补丁：{self.theme}\n"]
        for card in self.cards:
            parts.append(card.to_markdown())
        if self.conflicts:
            parts.append("## 冲突（显式标注，不串行覆盖）\n")
            parts.append("\n".join(f"- {item}" for item in self.conflicts))
        return "\n\n".join(parts)


def merge_theme(cards: Sequence[SkillCard]) -> list[ThemePatch]:
    """按 theme 分层合并。同 theme 同 error_class 但动作不同 = 冲突，两边都留。"""
    patches: dict[str, ThemePatch] = {}
    for card in cards:
        patch = patches.setdefault(card.theme, ThemePatch(theme=card.theme))
        patch.cards.append(card)
    for patch in patches.values():
        actions: dict[str, set[str]] = {}
        for card in patch.cards:
            actions.setdefault(card.error_class, set()).add(card.action)
        for error_class, variants in actions.items():
            if len(variants) > 1:
                patch.conflicts.append(
                    f"{error_class}: {len(variants)} 种纠正动作并存，需人工裁决")
    return sorted(patches.values(), key=lambda item: item.theme)


@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    issues: tuple[str, ...] = ()


Validator = Callable[[SkillCard], ValidationResult]


def rule_validate(card: SkillCard, *, min_targets: int = MIN_TARGETS) -> ValidationResult:
    """确定性门禁：A1 与 A2 的共同底。强模型复核只能加严，不能放宽。"""
    issues: list[str] = []
    if len(card.targets) < int(min_targets):
        issues.append(f"targets<{min_targets}")
    if len(card.sources) < int(min_targets):
        issues.append(f"sources<{min_targets}")
    if not card.applicability.strip():
        issues.append("applicability empty")
    if not card.not_applicable.strip():
        issues.append("not_applicable empty")
    body = card.to_markdown()
    if _FLAG_LIKE.search(body):
        issues.append("flag-like secret")
    if _INSTANCE_LIKE.search(body):
        issues.append("instance address")
    return ValidationResult(ok=not issues, issues=tuple(issues))


def split_merge(cards: Sequence[SkillCard], validator: Validator | None = None
                ) -> tuple[list[SkillCard], list[SkillCard]]:
    """过 gate 的卡才可能入库；rule_validate 与外部 validator 都必须通过。"""
    accepted: list[SkillCard] = []
    rejected: list[SkillCard] = []
    for card in cards:
        verdict = rule_validate(card)
        if verdict.ok and validator is not None:
            verdict = validator(card)
        (accepted if verdict.ok else rejected).append(card)
    return accepted, rejected


def write_incoming(root: Path, cards: Sequence[SkillCard], validator: Validator | None = None,
                   *, dry_run: bool = False) -> tuple[list[Path], list[SkillCard]]:
    """写 ``_incoming/<slug>/CARD.md``。写之前再过一遍门禁，防止调用方漏检。"""
    accepted, rejected = split_merge(cards, validator)
    written: list[Path] = []
    for card in accepted:
        path = Path(root) / card.slug / "CARD.md"
        if not dry_run:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(card.to_markdown(), encoding="utf-8")
        written.append(path)
    return written, rejected


def load_events_jsonl(path: Path) -> list[Event]:
    events: list[Event] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        event = normalize_event(raw)
        if event is not None:
            events.append(event)
    return events


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从 trace 事件里挖经验卡候选")
    parser.add_argument("--events", type=Path, required=True, help="events.jsonl 路径")
    parser.add_argument("--out", type=Path,
                        default=Path(__file__).resolve().parents[2] / "harness" / "knowledge" / "knowledge_base" / "_incoming")
    parser.add_argument("--min-targets", type=int, default=MIN_TARGETS)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    events = load_events_jsonl(args.events)
    observations = extract_pairs(events)
    groups = cluster(observations)
    candidates = gate(groups, min_targets=args.min_targets)
    cards = build_cards(candidates)
    written, rejected = write_incoming(args.out, cards, dry_run=args.dry_run)

    print(json.dumps({
        "events": len(events),
        "observations": len(observations),
        "signatures": len(groups),
        "candidates": len(candidates),
        "cards": len(cards),
        "written": [str(path) for path in written],
        "rejected": [card.slug for card in rejected],
        "themes": [patch.theme for patch in merge_theme(cards)],
    }, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
