"""显式黑板状态对象：持有持久化路径与数据，不再经模块级路径隐式读写。

归一化与截断规则承接自原 ``champion_agent.load_bb`` / ``save_bb``：

- 列表键 ``findings`` / ``credentials`` / ``failed_paths`` / ``hints`` 缺省为空列表；
- ``trials`` 由历史记录归一为 ``{technique: 指标}`` 映射；
- 落盘前按容量截断并脱敏。

读取、落盘与记录归一所需的辅助函数由装配方以 callable 注入，本模块不
import ``champion_agent``，可在 Linux/macOS/Windows 上独立实例化与测试。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Mapping

LIST_KEYS = ("findings", "credentials", "failed_paths", "hints", "explored", "claims")
TRIALS_KEY = "trials"
ENV_KEY = "environment"
# 与原 save_bb 一致的各列表保留条数上限。
TRIM_LIMITS = {"findings": 40, "credentials": 15, "failed_paths": 40, "hints": 10,
               "explored": 300, "claims": 60}


def normalize_blackboard(raw: Any, trial_records: Callable[[Any], list] | None = None) -> dict:
    """把任意读回的黑板内容归一为稳定结构；非 dict 时返回空黑板。"""
    if not isinstance(raw, Mapping):
        raw = {}
    bb: dict[str, Any] = dict(raw)
    for key in LIST_KEYS:
        if not isinstance(bb.get(key), list):
            bb[key] = []
    records = trial_records(bb.get(TRIALS_KEY)) if trial_records is not None else []
    normalized_trials: dict[str, dict] = {}
    for record in records:
        if not isinstance(record, Mapping) or not record.get("technique"):
            continue
        technique = str(record["technique"])
        normalized_trials[technique] = {
            key: value for key, value in record.items() if key != "technique"
        }
    bb[TRIALS_KEY] = normalized_trials
    if not isinstance(bb.get(ENV_KEY), dict):
        bb[ENV_KEY] = {}
    return bb


def default_blackboard() -> dict:
    return {key: [] for key in LIST_KEYS} | {TRIALS_KEY: {}, ENV_KEY: {}}


class Blackboard:
    """一次 CTF 运行拥有的黑板状态，数据可按 dict 直接读写。"""

    def __init__(self, path: Path | str, data: Mapping[str, Any], *,
                 redact: Callable[[Any], Any] | None = None,
                 atomic_json: Callable[..., None] | None = None,
                 read_artifact: Callable[[Path], Any] | None = None,
                 trial_records: Callable[[Any], list] | None = None):
        self.path = Path(path)
        self.data = normalize_blackboard(data, trial_records)
        self._redact = redact
        self._atomic_json = atomic_json
        self._read_artifact = read_artifact
        self._trial_records = trial_records

    @classmethod
    def load(cls, path: Path | str, *,
             redact: Callable[[Any], Any] | None = None,
             atomic_json: Callable[..., None] | None = None,
             read_artifact: Callable[[Path], Any] | None = None,
             trial_records: Callable[[Any], list] | None = None) -> "Blackboard":
        """从显式路径读回黑板；文件缺失或损坏时返回空黑板。"""
        board_path = Path(path)
        data: Any = None
        if read_artifact is not None and board_path.exists():
            try:
                data = read_artifact(board_path)
            except Exception:
                data = None
        if not isinstance(data, Mapping):
            data = default_blackboard()
        return cls(board_path, data, redact=redact, atomic_json=atomic_json,
                   read_artifact=read_artifact, trial_records=trial_records)

    def save(self) -> None:
        """按容量截断后脱敏落盘；辅助函数缺失时仅在内存截断。"""
        for key, limit in TRIM_LIMITS.items():
            value = self.data.get(key)
            if isinstance(value, list):
                self.data[key] = value[-limit:]
        if self._atomic_json is None:
            return
        payload = self._redact(self.data) if self._redact is not None else self.data
        self._atomic_json(self.path, payload)

    def as_dict(self) -> dict[str, Any]:
        return self.data


def _values(items: Any, kind: str | None = None) -> list[str]:
    out: list[str] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, Mapping):
            continue
        if kind is not None and item.get("type") != kind:
            continue
        value = str(item.get("value") or "").strip()
        if value:
            out.append(value)
    return list(dict.fromkeys(out))


def mark_explored(bb: Any, command: str) -> None:
    """把值出现在本次命令里的已发现实体标记为已行动（explored）。

    题型无关：只要实体值被用于一次工具调用，就视为已跟进；其余仍是待办线索。
    """
    if not isinstance(bb, dict) or not command:
        return
    cmd = str(command)
    explored = bb.get("explored")
    if not isinstance(explored, list):
        explored = bb["explored"] = []
    seen = {str(v) for v in explored}
    pools = (bb.get("findings"), bb.get("credentials"), bb.get("hints"))
    for pool in pools:
        for item in pool if isinstance(pool, list) else []:
            if not isinstance(item, Mapping):
                continue
            value = str(item.get("value") or "").strip()
            if value and value in cmd and value not in seen:
                explored.append(value)
                seen.add(value)


def unexplored_leads(bb: Any, limit: int = 12) -> list[str]:
    """返回尚未被任何命令行动过的已发现实体值（待办线索）。"""
    if not isinstance(bb, Mapping):
        return []
    explored = {str(v) for v in bb.get("explored") or []}
    leads: list[str] = []
    for kind in ("flag_candidate",):
        for v in _values(bb.get("hints"), kind):
            if v not in explored:
                leads.append(v)
    for v in _values(bb.get("credentials")):
        if v not in explored:
            leads.append(v)
    for kind in ("file", "url"):
        for v in _values(bb.get("findings"), kind):
            if v not in explored:
                leads.append(v)
    return list(dict.fromkeys(leads))[:limit]


def render_briefing(bb: Any, max_chars: int = 1800, max_lines: int = 24) -> str:
    """把运行时黑板渲染成紧凑、按优先级排序的"已发现状态"简报。

    题型无关：flag 候选 > 凭据 > 引用的文件 > URL > 端口 > 已排除路径。
    供每轮请求注入，使持久发现的线索跨压缩可见、可跟进。
    """
    if not isinstance(bb, Mapping):
        return ""
    max_chars = max(256, int(max_chars))
    findings = bb.get("findings")
    sections: list[str] = []
    env = bb.get(ENV_KEY) if isinstance(bb.get(ENV_KEY), Mapping) else {}
    if env.get("target_reachable") is False:
        sections.append("TARGET APPEARS DOWN (repeated connection failures). Re-verify "
                        "liveness and your session before further enumeration.")
    claims = bb.get("claims") if isinstance(bb.get("claims"), list) else []
    open_claims = [str(c.get("text"))[:120] for c in claims
                   if isinstance(c, Mapping) and c.get("verdict") == "open"]
    if open_claims:
        sections.append("Open claims to test: " + "; ".join(open_claims[-6:]))
    ruled = _values(bb.get("failed_paths"))
    if ruled:
        sections.append("Ruled out (do not re-probe): " + ", ".join(ruled)[:240])
    leads = unexplored_leads(bb)
    if leads:
        sections.append("Unexplored leads (discovered but not yet acted on; pursue these before re-probing): "
                        + "; ".join(v[:100] for v in leads[:10]))
    flags = _values(bb.get("hints"), "flag_candidate")
    if flags:
        sections.append("Flag candidates: " + ", ".join(flags)[:400])
    creds = _values(bb.get("credentials"))
    if creds:
        sections.append("Credentials seen: " + ", ".join(creds)[:300])
    files = _values(findings, "file")
    if files:
        sections.append("Files referenced: " + ", ".join(files)[:400])
    urls = _values(findings, "url")
    if urls:
        sections.append("URLs seen: " + ", ".join(urls)[:400])
    ports = [f"{p.get('port')}/{p.get('service', '?')}"
             for p in findings if isinstance(p, Mapping) and p.get("type") == "port"]
    if ports:
        sections.append("Open ports: " + ", ".join(dict.fromkeys(ports))[:200])
    selected: list[str] = []
    used = 0
    lines = 0
    for section in sections:
        cost = len(section) + 1
        section_lines = section.count("\n") + 1
        if used + cost > max_chars or lines + section_lines > max_lines:
            break
        selected.append(section)
        used += cost
        lines += section_lines
    return "\n".join(selected)
