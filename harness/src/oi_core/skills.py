"""Select small, task-relevant skill cards for the local v2 prompt.

Skills stay on disk as Markdown.  Only the matching card is injected, so the
system prompt does not grow with the whole skill library.

两级渐进披露（对齐 Claude Code 的 SKILL.md 能力）：

* 第一级索引： :func:`build_skill_index` 只读取每张卡的 frontmatter，不把正文
  带入索引； :func:`render_skill_index` 输出有长度上限的紧凑索引文本。
* 第二级按需加载： :func:`load_skill` 按名字读取完整 ``SKILL.md`` 正文，
  资源与脚本只列出相对路径，绝不执行。

条件激活规则：

* 技能声明了 ``paths``（glob 模式，逗号或 ``[a, b]`` 列表）时，只有任务给出的
  候选路径（``task["paths"]`` 或 ``task["challenge"]["files"]``）至少命中一个模式，
  才参与模型自动召回；未声明 ``paths`` 的技能按原逻辑参与。
* ``disable-model-invocation: true`` 的技能不参与模型自动召回。
* ``alwaysLoad`` / ``always-load`` 标记的技能由 :func:`always_loaded_skills` 取出。

边界：本模块只召回 ``<skill_root>/*/SKILL.md`` 方法/流程卡（"怎么做"），
按任务文本关键词打分；知识库召回（``ctf_tools/knowledge``）负责漏洞知识卡
与历史案卷（"是什么、既往经验"），扫描 KB 根的卡片子目录或 SQLite FTS5 索引。
两条路径目录、文件类型与召回依据互不重叠。
"""
from __future__ import annotations

import dataclasses
import fnmatch
import hashlib
import json
from dataclasses import dataclass
import re
from pathlib import Path

SKILL_KEYWORDS = {
    "injection": ("injection", "sqli", "sql", "xss", "ssti", "template",
                  "command", "rce", "deserial"),
    "business-logic": ("business", "logic", "checkout", "payment", "refund",
                       "coupon", "price", "order"),
    "deserialization": ("deserial", "pickle", "struts", "xstream", "phar",
                        "java serial"),
    "info-exposure": ("exposure", "debug", "source map", "stack", "secret",
                      "backup", "git", "source"),
    "origin-gate": ("origin", "cors", "proxy", "gateway", "host header"),
    "osint-persona": ("osint", "social", "weak password", "founder"),
    "webapp-entry": ("web", "http", "entry", "webapp", "browser"),
}
FALLBACK = "webapp-entry"
_SKILL_FILE = "SKILL.md"
_ARG_LIMIT = 2000
_INDEX_RE = re.compile(r"\$ARGUMENTS\[(\d+)\]")
_ORDINAL_RE = re.compile(r"\$(\d+)\b")

# 布尔字面量：true/false/1/0/yes/no，大小写不敏感；其余值按容错视为 False。
_TRUE_LITERALS = {"true", "1", "yes", "y", "on"}
_FALSE_LITERALS = {"false", "0", "no", "n", "off", ""}


def _task_text(task: dict) -> str:
    challenge = task.get("challenge") if isinstance(task.get("challenge"), dict) else {}
    return " ".join(str(item).lower() for item in (
        challenge.get("name", ""),
        challenge.get("description", ""),
        challenge.get("category", ""),
        " ".join(str(tag) for tag in (challenge.get("tags") or [])),
    ))


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """Parse a leading ``---`` block. Failure returns an empty mapping and the raw text."""
    lines = str(text or "").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, str(text or "")
    end = None
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            end = index
            break
    if end is None:
        return {}, str(text or "")
    meta: dict[str, str] = {}
    for line in lines[1:end]:
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        name = key.strip()
        if name:
            meta[name] = value.strip()
    body = "\n".join(lines[end + 1:])
    if text.endswith("\n"):
        body += "\n"
    return meta, body


# --- D10：技能定义解析 -------------------------------------------------------


def _normalize_key(key: str) -> str:
    """归一 frontmatter 键名：小写、下划线转连字符，兼容 snake/kebab 写法。"""
    return str(key or "").strip().lower().replace("_", "-")


def _meta_get(meta: dict[str, str], *names: str) -> str:
    """按规范名或其 snake/kebab 别名取值，缺省返回空串。"""
    normalized = {_normalize_key(name): value for name, value in meta.items()}
    for name in names:
        hit = normalized.get(_normalize_key(name))
        if hit is not None:
            return hit
    return ""


def _parse_bool(value: object) -> bool:
    """容错解析布尔字面量；无法识别的值按 False 处理，不抛异常。"""
    return str(value or "").strip().lower() in _TRUE_LITERALS


def _split_words(value: object) -> tuple[str, ...]:
    """按空白拆词，用于 ``arguments`` 这类空格分隔的参数名列表。"""
    return tuple(part for part in str(value or "").split() if part)


def _split_list(value: object) -> tuple[str, ...]:
    """解析逗号或行内 ``[a, b]`` 列表，去掉空项、首尾空白与成对引号。"""
    text = str(value or "").strip()
    if text.startswith("["):
        text = text[1:]
    if text.endswith("]"):
        text = text[:-1]
    parts: list[str] = []
    for part in text.split(","):
        cleaned = part.strip().strip("'\"").strip()
        if cleaned:
            parts.append(cleaned)
    return tuple(parts)


@dataclasses.dataclass(frozen=True)
class SkillDefinition:
    """一张 SKILL.md 的完整定义；冻结后调用方不得就地篡改。"""

    name: str
    description: str
    when_to_use: str
    arguments: tuple[str, ...]
    argument_hint: str
    allowed_tools: tuple[str, ...]
    model: str
    effort: str
    user_invocable: bool
    disable_model_invocation: bool
    context: str
    agent: str
    version: str
    paths: tuple[str, ...]
    hooks: object
    always_load: bool
    body: str
    directory: Path | None


def parse_skill_definition(text: str, *, directory: Path | None = None) -> SkillDefinition:
    """把 SKILL.md 文本解析为 :class:`SkillDefinition`。

    支持 Claude Code 的 frontmatter 字段：``name``、``description``、
    ``when_to_use`` / ``when-to-use``、``arguments``、``argument-hint``、
    ``allowed-tools``、``model``、``effort``、``user-invocable``、
    ``disable-model-invocation``、``context``、``agent``、``version``、
    ``paths``、``hooks``、``alwaysLoad`` / ``always-load``。snake_case 与
    kebab-case 别名均可识别。frontmatter 非法时容错返回默认值，不抛异常。
    """
    meta, body = parse_frontmatter(text)
    return SkillDefinition(
        name=_meta_get(meta, "name"),
        description=_meta_get(meta, "description"),
        when_to_use=_meta_get(meta, "when-to-use", "when_to_use"),
        arguments=_split_words(_meta_get(meta, "arguments")),
        argument_hint=_meta_get(meta, "argument-hint", "argument_hint"),
        allowed_tools=_split_list(_meta_get(meta, "allowed-tools", "allowed_tools")),
        model=_meta_get(meta, "model"),
        effort=_meta_get(meta, "effort"),
        user_invocable=_parse_bool(_meta_get(meta, "user-invocable", "user_invocable")),
        disable_model_invocation=_parse_bool(
            _meta_get(meta, "disable-model-invocation", "disable_model_invocation")),
        context=_meta_get(meta, "context"),
        agent=_meta_get(meta, "agent"),
        version=_meta_get(meta, "version"),
        paths=_split_list(_meta_get(meta, "paths", "path")),
        hooks=_meta_get(meta, "hooks"),
        always_load=_parse_bool(
            _meta_get(meta, "always-load", "always_load", "alwaysLoad")),
        body=body,
        directory=Path(directory) if directory is not None else None,
    )


def substitute_arguments(body: str, arguments: str | None, *,
                         argument_names: str = "",
                         skill_dir: Path | None = None,
                         session_id: str | None = None) -> str:
    """Replace named, indexed, and whole-string placeholders. No shell expansion.

    ``${CLAUDE_SKILL_DIR}`` 始终替换为技能目录的绝对路径；``${CLAUDE_SESSION_ID}``
    仅在传入 ``session_id`` 时替换，不传则保留原样。``$ARGUMENTS``、``$1/$2``
    与命名参数沿用既有规则，单值受 ``_ARG_LIMIT`` 截断。
    """
    text = str(body or "")
    if skill_dir is not None:
        text = text.replace("${CLAUDE_SKILL_DIR}", str(Path(skill_dir).resolve()))
    if session_id is not None:
        text = text.replace("${CLAUDE_SESSION_ID}", str(session_id))
    if arguments is None:
        return text
    raw = str(arguments)[:_ARG_LIMIT]
    values = raw.split()
    names = str(argument_names or "").split()
    named = {
        name: values[index][:_ARG_LIMIT]
        for index, name in enumerate(names) if index < len(values)
    }
    had_placeholder = (
        "${CLAUDE_SKILL_DIR}" in str(body or "")
        or "${CLAUDE_SESSION_ID}" in str(body or "")
        or "$ARGUMENTS" in text
        or _INDEX_RE.search(text) is not None
        or _ORDINAL_RE.search(text) is not None
        or any(f"${name}" in text for name in named)
    )

    def indexed(match: re.Match[str]) -> str:
        slot = int(match.group(1))
        if 0 <= slot < len(values):
            return values[slot][:_ARG_LIMIT]
        return ""

    def ordinal(match: re.Match[str]) -> str:
        slot = int(match.group(1)) - 1
        if 0 <= slot < len(values):
            return values[slot][:_ARG_LIMIT]
        return ""

    text = _INDEX_RE.sub(indexed, text)
    text = _ORDINAL_RE.sub(ordinal, text)
    for name, value in named.items():
        text = text.replace(f"${name}", value)
    if "$ARGUMENTS" in text:
        text = text.replace("$ARGUMENTS", raw)
    elif arguments and not had_placeholder:
        suffix = raw.strip()
        if suffix:
            text = text.rstrip() + "\n" + suffix
    return text


# --- D11：渐进披露、条件激活与动态发现 ---------------------------------------


def _unique_roots(root: Path, roots: list[Path] | None) -> list[Path]:
    ordered = [Path(item) for item in roots] if roots is not None else [Path(root)]
    unique: list[Path] = []
    seen: set[str] = set()
    for item in ordered:
        try:
            resolved = item.resolve()
        except OSError:
            continue
        key = str(resolved)
        if key in seen:
            continue
        seen.add(key)
        unique.append(resolved)
    return unique


def _skill_files(roots: list[Path], *, confined: bool = False) -> list[Path]:
    found: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.glob("*/" + _SKILL_FILE)):
            try:
                resolved = path.resolve()
                if confined and (resolved != path or not resolved.is_file()
                                 or resolved.stat().st_size > 1024 * 1024):
                    continue
                key = str(resolved)
            except (OSError, RuntimeError):
                continue
            if key in seen:
                continue
            seen.add(key)
            found.append(path)
    return found


def _resource_scripts(directory: Path) -> tuple[tuple[str, str], ...]:
    """列出技能目录下 ``resources/`` 与 ``scripts/`` 内文件的相对 POSIX 路径。

    只列路径，不读取内容、更不执行脚本；目录缺失时返回空清单。
    """
    resources: list[str] = []
    scripts: list[str] = []
    if not directory.is_dir():
        return (tuple(resources), tuple(scripts))
    for subdir_name, bucket in (("resources", resources), ("scripts", scripts)):
        subdir = directory / subdir_name
        if subdir.is_dir():
            for path in sorted(subdir.rglob("*")):
                if path.is_file():
                    bucket.append(path.relative_to(directory).as_posix())
    return (tuple(resources), tuple(scripts))


def _task_paths(task: dict) -> list[str]:
    """提取任务给出的候选文件路径：``task["paths"]`` 优先，其次 ``challenge["files"]``。"""
    candidates: list[str] = []
    raw = task.get("paths")
    if isinstance(raw, list):
        candidates.extend(str(item) for item in raw)
    challenge = task.get("challenge") if isinstance(task.get("challenge"), dict) else {}
    files = challenge.get("files")
    if isinstance(files, list):
        candidates.extend(str(item) for item in files)
    return candidates


def _paths_match(paths: tuple[str, ...], candidates: list[str]) -> bool:
    """glob 条件激活判定。

    未声明 ``paths``：按原逻辑参与召回（返回 True）。声明了 ``paths`` 但任务
    未给候选路径：无法证明适用，不参与召回（返回 False）。候选路径任一命中
    任一模式即视为匹配；同时匹配完整路径与 basename，跨平台走 fnmatch。
    """
    if not paths:
        return True
    if not candidates:
        return False
    for candidate in candidates:
        candidate_path = Path(candidate)
        for pattern in paths:
            if fnmatch.fnmatchcase(candidate, pattern) or fnmatch.fnmatchcase(
                    candidate_path.name, pattern):
                return True
    return False


@dataclasses.dataclass(frozen=True)
class SkillIndexEntry:
    """第一级索引条目：只含召回所需元数据，不含卡片正文。"""

    name: str
    description: str
    when_to_use: str
    paths: tuple[str, ...]
    always_load: bool
    disable_model_invocation: bool
    directory: Path
    resources: tuple[str, ...]
    scripts: tuple[str, ...]


def _entry_from_file(path: Path) -> SkillIndexEntry | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None
    definition = parse_skill_definition(raw, directory=path.parent)
    resources, scripts = _resource_scripts(path.parent)
    return SkillIndexEntry(
        name=definition.name or path.parent.name,
        description=definition.description,
        when_to_use=definition.when_to_use,
        paths=definition.paths,
        always_load=definition.always_load,
        disable_model_invocation=definition.disable_model_invocation,
        directory=path.parent,
        resources=resources,
        scripts=scripts,
    )


def build_skill_index(root: Path, *, roots: list[Path] | None = None,
                      max_entries: int | None = None) -> list[SkillIndexEntry]:
    """扫描技能根，返回不含正文的索引条目；``max_entries`` 封顶（None 不封顶）。"""
    entries: list[SkillIndexEntry] = []
    for path in _skill_files(_unique_roots(root, roots)):
        entry = _entry_from_file(path)
        if entry is not None:
            entries.append(entry)
    if max_entries is not None and max_entries >= 0:
        entries = entries[:max_entries]
    return entries


def render_skill_index(entries: list[SkillIndexEntry], limit: int = 4000) -> str:
    """把索引条目渲染为紧凑文本，长度不超过 ``limit``。"""
    lines: list[str] = []
    for entry in entries:
        line = f"- {entry.name}: {entry.description}".rstrip(": ")
        if entry.when_to_use:
            line += f" | when: {entry.when_to_use}"
        if entry.paths:
            line += f" | paths: {', '.join(entry.paths)}"
        lines.append(line)
    return "\n".join(lines)[:limit]


def load_skill(root: Path, name: str, *, roots: list[Path] | None = None,
               arguments: str | None = None,
               session_id: str | None = None) -> SkillDefinition | None:
    """按名字按需加载完整技能定义与正文；找不到返回 None。

    资源与脚本只在定义里列出相对路径，不执行任何外部命令。
    """
    target: Path | None = None
    for candidate_root in _unique_roots(root, roots):
        candidate = candidate_root / name / _SKILL_FILE
        if candidate.is_file():
            target = candidate
            break
    if target is None:
        return None
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return None
    definition = parse_skill_definition(raw, directory=target.parent)
    body = substitute_arguments(
        definition.body, arguments,
        argument_names=" ".join(definition.arguments),
        skill_dir=target.parent,
        session_id=session_id,
    )
    return dataclasses.replace(definition, body=body)


def always_loaded_skills(root: Path, roots: list[Path] | None = None) -> list[SkillDefinition]:
    """返回标记 ``alwaysLoad`` / ``always-load`` 的技能完整定义列表。"""
    loaded: list[SkillDefinition] = []
    for entry in build_skill_index(root, roots=roots):
        if not entry.always_load:
            continue
        definition = load_skill(root, entry.name, roots=roots)
        if definition is not None:
            loaded.append(definition)
    return loaded


def discover_skill_roots(start: Path, *, marker: str = ".claude/skills",
                        max_depth: int = 10) -> list[Path]:
    """从给定文件/目录向上逐层查找存在的 marker 目录，realpath 去重。

    ``start`` 为文件时从其父目录开始；沿父链最多向上 ``max_depth`` 层。
    命中的 marker 目录解析为 realpath 后去重，保留发现顺序。
    """
    start_path = Path(start)
    current = start_path.parent if start_path.is_file() else start_path
    roots: list[Path] = []
    seen: set[str] = set()
    for _ in range(max_depth + 1):
        candidate = current / marker
        if candidate.is_dir():
            try:
                resolved = candidate.resolve()
            except OSError:
                resolved = candidate
            key = str(resolved)
            if key not in seen:
                seen.add(key)
                roots.append(resolved)
        parent = current.parent
        if parent == current:
            break
        current = parent
    return roots


@dataclass(frozen=True)
class SkillStep:
    """One externally verifiable condition. Values are never copied to events."""
    id: str
    kind: str
    value: str

    def __post_init__(self):
        if not isinstance(self.id, str) or not re.fullmatch(r"[\w.-]{1,48}", self.id):
            raise ValueError("invalid step id")
        if self.kind not in ("read", "write", "list", "tool", "answer", "contains"):
            raise ValueError("unknown step predicate")
        if not isinstance(self.value, str) or not self.value.strip() or len(self.value) > 512:
            raise ValueError("invalid step value")


@dataclass(frozen=True)
class SkillCard:
    """Pass to AgentRuntime(skills=...). Embedded cards are observed, never added."""
    name: str
    body: str
    steps: tuple[SkillStep, ...] = ()
    version: str = ""
    source: str = "sdk"
    embedded: bool = False
    invalid_steps: bool = False

    def __post_init__(self):
        if not isinstance(self.body, str) or not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("invalid skill card")
        if self.source not in ("sdk", "explicit", "auto", "fallback"):
            raise ValueError("unknown skill source")
        steps = tuple(self.steps)
        if (len(steps) > 32 or not all(isinstance(x, SkillStep) for x in steps)
                or len({x.id for x in steps}) != len(steps)):
            raise ValueError("invalid or duplicate skill steps")
        object.__setattr__(self, "steps", steps)

    @property
    def digest(self):
        return hashlib.sha256(self.body.encode("utf-8", "replace")).hexdigest()


def _card(meta, name, rendered, source):
    # A single JSON frontmatter line is optional. No guessing from markdown prose.
    raw = meta.get("oi_steps", "[]")
    args = dict(name=name, body=rendered, version=meta.get("version", "")[:64],
                source=source)
    try:
        if len(raw) > 16384:
            raise ValueError("oversized step declaration")
        items = json.loads(raw)
        if not isinstance(items, list) or len(items) > 32:
            raise ValueError("expected step array")
        steps = []
        for item in items:
            if not isinstance(item, dict) or "id" not in item or len(item) != 2:
                raise ValueError("each step must have id and one predicate")
            key = next(k for k in item if k != "id")
            steps.append(SkillStep(item["id"], key, item[key]))
        return SkillCard(**args, steps=tuple(steps))
    except (ValueError, TypeError, RecursionError):
        return SkillCard(**args, invalid_steps=True)


def select_skill_cards(task: dict, root: Path, limit: int = 2, *,
                       roots: list[Path] | None = None, arguments: str | None = None,
                       names: tuple[str, ...] = (), fallback: bool = True,
                       confined: bool = False) -> list[SkillCard]:
    """Keep full rendered bodies until request assembly so clipping is measurable."""
    text = _task_text(task)
    scored = []
    explicit = {}
    for path in _skill_files(_unique_roots(root, roots), confined=confined):
        if names and path.parent.name not in names:
            continue
        try:
            raw = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        meta, body = parse_frontmatter(raw)
        name = meta.get("name") or path.parent.name
        keywords = SKILL_KEYWORDS.get(path.parent.name, (path.parent.name.replace("-", " "),))
        if meta.get("name") and meta["name"] != path.parent.name:
            keywords = keywords + SKILL_KEYWORDS.get(meta["name"], ())
        score = sum(1 for keyword in keywords if keyword in text)
        for field in ("description", "when_to_use"):
            phrase = str(meta.get(field) or "").strip().lower()
            if phrase and phrase in text:
                score += 1
        if names:
            score = 1
        if score:
            rendered = substitute_arguments(
                body if meta else raw,
                arguments,
                argument_names=meta.get("arguments", ""),
                skill_dir=path.parent,
            )
            if names:
                explicit.setdefault(path.parent.name, _card(meta, name, rendered, "explicit"))
            else:
                scored.append((score, name, _card(meta, name, rendered, "auto")))
    if names:
        return [explicit[key] for key in names if key in explicit][:max(0, limit)]
    if not scored and fallback and not confined:
        fallback_root = _unique_roots(root, roots)[:1]
        fallback = (fallback_root[0] / FALLBACK / _SKILL_FILE) if fallback_root else Path(root) / FALLBACK / _SKILL_FILE
        if fallback.is_file():
            try:
                raw = fallback.read_text(encoding="utf-8")
            except OSError:
                raw = ""
            meta, body = parse_frontmatter(raw)
            rendered = substitute_arguments(
                body if meta else raw, arguments,
                argument_names=meta.get("arguments", ""),
                skill_dir=fallback.parent,
            )
            name = meta.get("name") or FALLBACK
            scored.append((0, name, _card(meta, name, rendered, "fallback")))
    return [card for _, _, card in
            sorted(scored, key=lambda item: (-item[0], item[1]))[:max(0, limit)]]


def _entry_score(entry: SkillIndexEntry, text: str) -> int:
    """旧关键词打分：目录名/技能名关键词 + description/when_to_use 短语匹配。"""
    keywords = SKILL_KEYWORDS.get(entry.directory.name,
                                  (entry.directory.name.replace("-", " "),))
    if entry.name and entry.name != entry.directory.name:
        keywords = keywords + SKILL_KEYWORDS.get(entry.name, ())
    score = sum(1 for keyword in keywords if keyword in text)
    for phrase in (entry.description, entry.when_to_use):
        phrase = str(phrase or "").strip().lower()
        if phrase and phrase in text:
            score += 1
    return score


def select_skills(task: dict, root: Path, limit: int = 2, *,
                  roots: list[Path] | None = None,
                  arguments: str | None = None,
                  session_id: str | None = None) -> list[tuple[str, str]]:
    """召回与任务相关的技能卡；条件激活与旧关键词打分结合。

    前三参数签名保持 ``(task, root, limit)`` 不变。被
    ``disable-model-invocation`` 标记、或 ``paths`` 条件不命中的技能不参与模型
    自动召回；无命中时回退到 ``webapp-entry``。单卡正文截断 3000 字符。
    """
    text = _task_text(task)
    candidates = _task_paths(task)
    scored: list[tuple[int, str, str]] = []
    for entry in build_skill_index(root, roots=roots):
        if entry.disable_model_invocation:
            continue
        if not _paths_match(entry.paths, candidates):
            continue
        score = _entry_score(entry, text)
        if score:
            definition = load_skill(root, entry.name, roots=roots,
                                    arguments=arguments, session_id=session_id)
            rendered = definition.body if definition is not None else ""
            scored.append((score, entry.name, rendered[:3000]))
    if not scored:
        fallback_root = _unique_roots(root, roots)[:1]
        fallback = (fallback_root[0] / FALLBACK / _SKILL_FILE) if fallback_root else Path(root) / FALLBACK / _SKILL_FILE
        if fallback.is_file():
            try:
                raw = fallback.read_text(encoding="utf-8")
            except OSError:
                raw = ""
            definition = parse_skill_definition(raw, directory=fallback.parent)
            rendered = substitute_arguments(
                definition.body if definition.name or definition.description else raw,
                arguments,
                argument_names=" ".join(definition.arguments),
                skill_dir=fallback.parent,
                session_id=session_id,
            )
            scored.append((0, definition.name or FALLBACK, rendered[:3000]))
    selected = []
    for _, name, card in sorted(scored, key=lambda item: (-item[0], item[1]))[:max(0, limit)]:
        selected.append((name, card))
    return selected


def format_skills(skills: list[tuple[str, str]], limit: int = 6000) -> str:
    parts = []
    for name, text in skills:
        parts.append(f"### {name}\n{text.strip()}")
    return "\n\n".join(parts)[:limit]
