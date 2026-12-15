"""把知识库命中渲染进角色快照。

渲染是 fail-open 的：索引不存在、查询异常或没有命中，都返回空字符串，
调用方不需要为知识库是否存在写分支。
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from .query import KnowledgeQuery, KnowledgePacket, search, to_packet
from .store import KnowledgeStore
from .taxonomy import normalize_ids

ROLE_BUDGETS = {
    "planner": 1500,
    "worker": 3000,
    "analyst": 1000,
    "leader": 3000,
    "scout": 1200,
}

HEADER = "## 知识库命中（按需 knowledge_read 读全文）"
PACKET_CHARS = 360
DEFAULT_BUDGET = 1500

_ATTACK_ID_RE = re.compile(r"\bT\d{4}(?:\.\d{3})?\b", re.IGNORECASE)
_CWE_ID_RE = re.compile(r"\bCWE-\d+\b", re.IGNORECASE)
_MAX_TEXT = 1200


def _snapshot_text(snapshot: Mapping[str, Any]) -> str:
    """把快照里可用于检索的文本拼成一段。"""
    parts: list[str] = []
    for key in ("title", "name", "category", "challenge_id", "service"):
        value = snapshot.get(key)
        if isinstance(value, (list, tuple, set)):
            parts.extend(str(item) for item in value if item)
        elif value not in (None, ""):
            parts.append(str(value))

    ports = snapshot.get("ports")
    if isinstance(ports, Mapping):
        parts.extend(str(item) for item in ports.keys())
        parts.extend(str(item) for item in ports.values() if isinstance(item, str))
    elif isinstance(ports, (list, tuple, set)):
        parts.extend(str(item) for item in ports if item is not None)
    elif ports not in (None, ""):
        parts.append(str(ports))

    tags = snapshot.get("tags")
    if isinstance(tags, str):
        parts.append(tags)
    elif isinstance(tags, (list, tuple, set)):
        parts.extend(str(item) for item in tags if item)

    description = snapshot.get("description")
    if description not in (None, ""):
        parts.append(str(description))

    text = " ".join(part.strip() for part in parts if str(part).strip())
    return " ".join(text.split())[:_MAX_TEXT]


def _query_text(snapshot: Mapping[str, Any]) -> str:
    """优先用题名与标签做检索，避免描述里的通用词把结果带偏。"""
    parts: list[str] = []
    for key in ("title", "name", "challenge_id"):
        value = snapshot.get(key)
        if value not in (None, ""):
            parts.append(str(value))
    tags = snapshot.get("tags")
    if isinstance(tags, str):
        parts.append(tags)
    elif isinstance(tags, (list, tuple, set)):
        parts.extend(str(item) for item in tags if item)
    return " ".join(" ".join(parts).split())


_CATEGORY_CARD = {
    "web": "K-RECIPE-method-card-web",
    "pwn": "K-RECIPE-method-card-pwn",
    "reverse": "K-RECIPE-method-card-pwn",
    "crypto": "K-RECIPE-method-card-crypto",
    "ai": "K-RECIPE-method-card-ai",
}


# 平台标签与技能名的同义词。平台常用 OWASP/题型标签，技能库用攻击手法命名。
_TAG_ALIASES = {
    "origin-trust": "origin-gate",
    "origin": "origin-gate",
    "2fa-bypass": "weak-auth",
    "otp": "weak-auth",
    "authentication-failures": "weak-auth",
    "jwt": "jwt-attack",
    "jwks": "jwks-attack",
    "template-injection": "ssti-attack",
    "ssti": "ssti-attack",
    "sqli": "sql-injection",
    "sql-injection": "sql-injection",
    "ssrf": "ssrf-attack",
    "prototype-pollution": "prototype-pollution",
    "race-condition": "race-condition",
    "request-smuggling": "request-smuggling",
    "deserialization": "deserialization",
    "business-logic": "business-logic",
    "idor": "business-logic",
    "error-handling": "error-handling",
    "sourcemap": "webapp-entry",
    "bundle": "webapp-entry",
    "osint": "osint-persona",
    "agentic-ai": "ai",
    "agentic": "ai",
    "prompt-injection": "ai",
    "prompt-injection-bypass": "ai",
    "llm": "ai",
    "jailbreak": "ai",
}


def _normalize_tag(value: Any) -> str:
    """标签比较时忽略连字符/下划线差异，并做平台标签到技能名的同义映射。"""
    tag = str(value or "").strip().lower().replace("_", "-")
    return _TAG_ALIASES.get(tag, tag)


def _wanted_tags(snapshot: Mapping[str, Any]) -> tuple[str, ...]:
    """快照标签归一化后去重；用于标签硬过滤。"""
    tags = snapshot.get("tags")
    values = tags if isinstance(tags, (list, tuple, set)) else [tags]
    return tuple(sorted({_normalize_tag(item) for item in values if item}))


def _category_card(snapshot: Mapping[str, Any], store: KnowledgeStore) -> KnowledgePacket | None:
    """按平台分类补一张方法卡，避免检索不到时完全没有该分类的上下文。"""
    category = str(snapshot.get("category") or "").strip().lower()
    card_id = _CATEGORY_CARD.get(category)
    if not card_id:
        tags = snapshot.get("tags")
        joined = " ".join(tags) if isinstance(tags, (list, tuple, set)) else str(tags or "")
        if "ai" in joined.lower():
            card_id = _CATEGORY_CARD["ai"]
    if not card_id:
        return None
    node = store.get(card_id)
    return to_packet(node) if node is not None else None


def _rerank(
    packets: list[KnowledgePacket],
    snapshot: Mapping[str, Any],
    attack_ids: tuple[str, ...] = (),
    cwe_ids: tuple[str, ...] = (),
) -> list[KnowledgePacket]:
    """按标签/题名/编号命中重排，并丢掉完全靠通用词命中的噪声。"""
    wanted = set(_wanted_tags(snapshot))
    title = str(snapshot.get("title") or snapshot.get("name") or "").lower()
    title_terms = {item for item in re.findall(r"[a-z0-9_-]{3,}", title)}
    wanted_ids = {item.upper() for item in (*attack_ids, *cwe_ids)}

    def tag_hits(packet_tags: set[str]) -> int:
        """标签允许前缀匹配：jwt 命中 jwt-attack，ssrf 命中 ssrf-attack。"""
        hits = 0
        for wanted_tag in wanted:
            if any(
                actual == wanted_tag
                or actual.startswith(wanted_tag + "-")
                or wanted_tag.startswith(actual + "-")
                for actual in packet_tags
            ):
                hits += 1
        return hits

    if not wanted and not title_terms and not wanted_ids:
        return packets[:10]

    def score(packet: KnowledgePacket) -> tuple[float, float]:
        packet_tags = {_normalize_tag(item) for item in packet.tags}
        tag_hit_count = tag_hits(packet_tags)
        packet_title_terms = set(re.findall(r"[a-z0-9_-]{3,}", packet.title.lower()))
        title_hits = len(title_terms & (packet_tags | packet_title_terms))
        packet_ids = {
            item.split(":", 1)[1].upper()
            for item in normalize_ids({"taxonomy": dict(packet.taxonomy)})
        }
        id_hits = len(wanted_ids & packet_ids)
        actionable = 1.0 if packet.type in ("recipe", "lesson", "case", "template") else 0.0
        return (
            tag_hit_count * 3 + title_hits * 2 + id_hits * 3 + actionable + packet.confidence,
            packet.confidence,
        )

    scored = [(score(packet), packet) for packet in packets]
    scored.sort(key=lambda item: item[0], reverse=True)
    # 无标签/题名/编号命中时只剩 1.0 + confidence，低于 2.5 的一律视为噪声。
    return [packet for value, packet in scored if value[0] >= 2.5][:10]


def _budget(role: str, max_chars: int | None) -> int:
    """计算输出预算：显式 max_chars 优先，否则按角色。"""
    if max_chars is not None:
        try:
            return max(0, int(max_chars))
        except (TypeError, ValueError):
            pass
    name = str(role or "worker").strip().lower()
    return int(ROLE_BUDGETS.get(name, DEFAULT_BUDGET))


def render_for_snapshot(
    snapshot: Mapping[str, Any],
    role: str = "worker",
    store: KnowledgeStore | None = None,
    max_chars: int | None = None,
) -> str:
    """为角色快照生成知识库命中片段；无命中或无索引时返回空串。"""
    if not isinstance(snapshot, Mapping):
        return ""

    budget = _budget(role, max_chars)
    if budget <= len(HEADER):
        return ""

    owns_store = False
    active = store
    try:
        text = _snapshot_text(snapshot)
        compact = _query_text(snapshot)
        attack_ids = tuple(sorted({item.upper() for item in _ATTACK_ID_RE.findall(text)}))
        cwe_ids = tuple(sorted({item.upper() for item in _CWE_ID_RE.findall(text)}))
        if not text and not attack_ids and not cwe_ids:
            return ""

        if active is None:
            active = KnowledgeStore.open()
            owns_store = True

        query = KnowledgeQuery(
            text=compact or text,
            attack_ids=attack_ids,
            cwe_ids=cwe_ids,
            limit=30,
        )
        # 提示词优先给可执行/实测内容，分类节点只在没有前者时兜底。
        actionable = KnowledgeQuery(
            text=compact or text,
            attack_ids=attack_ids,
            cwe_ids=cwe_ids,
            domains=("engineering", "case", "oss", "awd"),
            limit=30,
        )
        packets = search(active, actionable)
        if not packets:
            packets = search(active, query)
        if not packets and (attack_ids or cwe_ids):
            # 编号过滤太严时退回到纯文本检索，避免"有编号但无命中"。
            packets = search(active, KnowledgeQuery(text=text, limit=30))

        # FTS 对平台标签和技能名的差异不敏感，额外做一次标签硬过滤并合并。
        wanted_tags = _wanted_tags(snapshot)
        if wanted_tags:
            tagged = search(
                active,
                KnowledgeQuery(
                    tags=wanted_tags,
                    domains=("engineering", "case", "oss", "awd"),
                    limit=30,
                ),
            )
            seen = {packet.id for packet in packets}
            packets.extend(packet for packet in tagged if packet.id not in seen)
        packets = _rerank(packets, snapshot, attack_ids, cwe_ids)

        card = _category_card(snapshot, active)
        if card is not None:
            packets = [item for item in packets if item.id != card.id]
            packets.insert(0, card)

        lines = [HEADER]
        used = len(HEADER)
        for packet in packets:
            line = packet.render(PACKET_CHARS)
            if not line:
                continue
            if used + 1 + len(line) > budget:
                break
            lines.append(line)
            used += 1 + len(line)
        if len(lines) == 1:
            return ""
        return "\n".join(lines)
    except Exception:
        return ""
    finally:
        if owns_store and active is not None:
            try:
                active.close()
            except Exception:
                pass


__all__ = ["ROLE_BUDGETS", "render_for_snapshot"]
