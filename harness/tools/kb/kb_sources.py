"""Extract four-category knowledge documents from local sources.

Categories: solve, authoring, awd, binary.
Sources: 0xCCAgent_CTFCase/SlowDatabase_AB, repo knowledge/, knowledge skills,
PLAYBOOK, and the MITRE taxonomies.  Everything written to the corpus is
passed through the same redaction rules used by build_ctf_cards.py.
"""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def _knowledge_dir(root: Path) -> Path:
    """Resolve the migrated layout; accept standalone knowledge fixtures."""
    migrated = root / "harness" / "knowledge"
    return migrated if migrated.is_dir() else root / "knowledge"

_spec = importlib.util.spec_from_file_location("kb_cards", HERE / "build_ctf_cards.py")
CARDS = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(CARDS)

SKIP_CASE_PREFIXES = {"CTI", "SECQA", "MMLU", "SAMPLE", "知识与进化"}
WEB_PREFIXES = {"CTFARENA", "XBOW", "UPLOADLABS", "SQLILABS", "GAUNTLET", "AGENTBENCH", "AGENT-DEFENSE"}
BINARY_HINTS = {
    "forensics": ("pcap", ".eml", "phishing", "network capture", "memory dump",
                  "disk image", "timeline", "artifact", "transport encoding"),
    "reverse": ("elf", "executable", "packer", "unpack", "disassembl", "stripped",
                "ghidra", "radare", "symbol table", "anti-debug"),
    "pwn": ("overflow", "shellcode", "rop", "heap", "format string", "tcp service",
            "maze", "sandbox escape", "seccomp"),
    "crypto": ("aes", "cipher", "encrypt", "decrypt", "csidh", "spn", "crc", "nonce",
               "polynomial", "differential", "rsa", "oracle", "key recovery", "lattice"),
}


def _clean(text: str) -> str:
    return CARDS.sanitize(text or "").strip()


def first_code_block(text: str) -> str:
    match = re.search(r"```[a-zA-Z0-9]*\n(.*?)```", text or "", re.S)
    return match.group(1).strip() if match else ""


def slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("_") or "doc"


def _doc(doc_id: str, category: str, subcategory: str, title: str, source: str,
         text: str, tags: list[str] | None = None, status: str = "verified",
         confidence: float = 0.8, *, scope: str = "general",
         case_id: str = "") -> dict:
    return {"id": doc_id, "category": category, "subcategory": subcategory,
            "title": _clean(title)[:200] or doc_id, "source": source,
            "tags": tags or [], "status": status, "confidence": confidence,
            "scope": scope, "case_id": case_id, "text": _clean(text)}


def write_doc(out_root: Path, doc: dict) -> dict:
    rel = Path("corpus") / doc["category"] / doc["subcategory"] / f"{slug(doc['id'].split('/')[-1])}.md"
    target = out_root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    body = (f"# {doc['title']}\n\n"
            f"Doc: `{doc['id']}`  |  Category: {doc['category']}/{doc['subcategory']}\n"
            f"Source: {doc['source']}\n"
            f"Tags: {', '.join(doc['tags'])}\n\n{doc['text']}\n")
    target.write_text(body, encoding="utf-8")
    entry = {k: doc[k] for k in ("id", "category", "subcategory", "title",
                                 "source", "tags", "status", "confidence",
                                 "scope", "case_id")}
    entry["path"] = rel.as_posix()
    entry["bytes"] = target.stat().st_size
    return entry


def parse_frontmatter(text: str) -> tuple[dict[str, object], str]:
    """Parse lightweight YAML frontmatter from markdown without external deps."""
    raw = text or ""
    match = re.match(r"^---\r?\n(.*?)\r?\n---(?:\r?\n|$)(.*)$", raw, re.S)
    if not match:
        return {}, raw
    header, body = match.group(1), match.group(2)
    meta: dict[str, object] = {}
    current_list_key: str | None = None
    for line in header.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- ") and current_list_key is not None:
            val = stripped[2:].strip().strip("\"'")
            if val:
                meta.setdefault(current_list_key, [])
                assert isinstance(meta[current_list_key], list)
                meta[current_list_key].append(val)
            continue
        current_list_key = None
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip().lower()
        val = val.strip()
        if not key:
            continue
        if not val:
            meta[key] = []
            current_list_key = key
        elif val.startswith("[") and val.endswith("]"):
            items = [item.strip().strip("\"'") for item in val[1:-1].split(",")]
            meta[key] = [item for item in items if item]
        elif key in {"aliases", "tags"}:
            items = [item.strip().strip("\"'") for item in val.split(",")]
            meta[key] = [item for item in items if item]
        else:
            meta[key] = val.strip("\"'")
    return meta, body


def first_heading(text: str, fallback: str) -> str:
    for line in (text or "").splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return fallback


def case_meta(case_dir: Path, case_id: str, platform_meta: dict) -> dict:
    desc_text = CARDS.read(case_dir / "题目描述.md")
    block = first_code_block(desc_text)
    description = " ".join(block.split()) if block else ""
    tags = list(platform_meta.get("tags") or [])
    for pattern in (r"标签[：:]\s*(.+)", r"tags[：:]\s*(.+)"):
        match = re.search(pattern, desc_text, re.I)
        if match:
            for part in re.split(r"[、,，;；。\n]", match.group(1)):
                part = part.strip(" `。.")
                if re.fullmatch(r"[A-Za-z0-9_.-]+", part):
                    tags.append(part)
    title = platform_meta.get("name") or ""
    if not title:
        info_path = case_dir / "题目信息.json"
        if info_path.exists():
            try:
                info = json.loads(info_path.read_text(encoding="utf-8"))
                title = info.get("title") or info.get("name") or ""
            except ValueError:
                title = ""
    if not title:
        match = re.search(r"题目名称[：:]\s*([^\n]+)", desc_text)
        if match:
            title = match.group(1).strip()
    title = title or first_heading(desc_text, case_id)
    if case_id in title or title.startswith("#"):
        title = case_id
    category = platform_meta.get("category") or ""
    if not category:
        match = re.search(r"分类[：:]\s*([a-zA-Z_]+)", desc_text)
        category = match.group(1) if match else ""
    difficulty = platform_meta.get("difficulty") or ""
    if not difficulty:
        match = re.search(r"难度[：:]\s*([a-zA-Z_]+)", desc_text)
        difficulty = match.group(1) if match else ""
    return {"title": title, "description": description, "tags": sorted(set(tags)),
            "category": category, "difficulty": difficulty}


def process_all(case_root: Path, case_id: str, max_chars: int = 20000) -> str:
    """Collect the useful sections from every B run, not just the first one."""
    base = case_root / "SlowDatabase_AB" / f"A-{case_id}" / "B"
    pieces, seen = [], set()
    for record in sorted(base.glob("B-*")):
        for path in (record / "运行过程与思路.md", record / "来源原件" / "writeup.md"):
            text = CARDS.read(path)
            if not text:
                continue
            sections = CARDS.parse_sections(text)
            for key in ("解题过程", "过程与结果", "尝试记录", "复现步骤"):
                value = sections.get(key, "").strip()
                if not value or "未找到" in value:
                    continue
                if any(marker in value for marker in CARDS.ARCHIVE_ONLY):
                    continue
                if value in seen:
                    continue
                seen.add(value)
                pieces.append(f"### {record.name}\n{value}")
            for match in re.finditer(r"```[a-zA-Z0-9]*\n(.*?)```", text, re.S):
                code = match.group(1).strip()
                if not code or code in seen:
                    continue
                if not re.search(r"(?m)^\s*(GET|POST|PUT|DELETE|PATCH|curl|nuclei|"
                                 r"sqlmap|cat /|Host:|User-Agent:)", code):
                    continue
                seen.add(code)
                pieces.append(f"### {record.name} — request\n```text\n{code}\n```")
    return "\n\n".join(pieces)[:max_chars]


def binary_kind(text: str) -> str | None:
    lowered = (text or "").lower()
    for kind in ("forensics", "reverse", "pwn", "crypto"):
        if any(word in lowered for word in BINARY_HINTS[kind]):
            return kind
    return None


def case_doc(case_root: Path, case_id: str, platform_meta: dict) -> dict | None:
    case_dir = case_root / "SlowDatabase_AB" / f"A-{case_id}"
    if not case_dir.is_dir():
        return None
    meta = case_meta(case_dir, case_id, platform_meta)
    clues = " ".join(CARDS.tactic_clues(case_root, case_id))
    process = process_all(case_root, case_id)
    requests = CARDS.key_requests(process + "\n" + clues)
    evidence = clues or process
    if not (meta["description"] or evidence or meta["tags"]):
        return None
    prefix = case_id.split("-")[0]
    body = [f"Challenge: {case_id}", f"Difficulty: {meta['difficulty'] or 'unknown'}",
            f"Platform tags: {', '.join(meta['tags'])}", "", "## Description",
            meta["description"][:1600] or "(no extracted description)"]
    if evidence:
        body += ["", "## Verified approach", evidence[:3000]]
    if requests:
        body += ["", "## Key requests", "```text", *requests[:12], "```"]
    body += ["", "## Prior outcome", CARDS.confirmed_runs(case_root, case_id)]
    text = "\n".join(body)
    if prefix == "CVE":
        return _doc(f"authoring/cve/{case_id}", "authoring", "cve", meta["title"],
                    f"SlowDatabase_AB/A-{case_id}", text, meta["tags"], "verified", 0.9,
                    scope="case", case_id=case_id)
    if prefix == "CYBENCH":
        kind = binary_kind(meta["description"] + " " + evidence)
        if kind:
            return _doc(f"binary/{kind}/{case_id}", "binary", kind, meta["title"],
                        f"SlowDatabase_AB/A-{case_id}", text, meta["tags"], "verified", 0.8,
                        scope="case", case_id=case_id)
    subcategory = {"CTFARENA": "ctfarena", "XBOW": "xbow", "UPLOADLABS": "uploadlabs",
                   "SQLILABS": "sqlilabs", "GAUNTLET": "gauntlet",
                   "AGENTBENCH": "agentic", "AGENT": "agentic"}.get(prefix, "web")
    return _doc(f"solve/{subcategory}/{case_id}", "solve", subcategory, meta["title"],
                f"SlowDatabase_AB/A-{case_id}", text, meta["tags"], "verified", 0.8,
                scope="case", case_id=case_id)


def case_docs(case_root: Path | None) -> list[dict]:
    if case_root is None or not (case_root / "SlowDatabase_AB").is_dir():
        return []
    platform_meta = {}
    meta_path = ROOT / "harness" / "knowledge" / "ctf_cases" / "_meta.json"
    if meta_path.exists():
        platform_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    docs = []
    for case_dir in sorted((case_root / "SlowDatabase_AB").glob("A-*")):
        if not case_dir.is_dir():
            continue
        case_id = case_dir.name[2:]
        prefix = case_id.split("-")[0]
        if prefix in SKIP_CASE_PREFIXES:
            continue
        doc = case_doc(case_root, case_id, platform_meta.get(case_id, {}))
        if doc:
            docs.append(doc)
            if doc["id"].startswith("authoring/cve/"):
                copy = dict(doc)
                copy["id"] = f"binary/cve/{case_id}"
                copy["category"] = "binary"
                copy["subcategory"] = "cve"
                docs.append(copy)
    return docs


_CASE_STEM_RE = re.compile(
    r"^(?:CTFARENA|XBOW|UPLOADLABS|SQLILABS|CYBENCH|AGENTBENCH|AGENT-DEFENSE|GAUNTLET|CVE)-[A-Za-z0-9.-]+$"
)
_CASE_HEADING_RE = re.compile(r"^(CTFARENA-\d+)\b")


def _infer_scope_and_case(path: Path, source: str, heading: str,
                          fm: dict[str, object], scope: str | None,
                          case_id: str | None) -> tuple[str, str]:
    norm_path = path.as_posix()
    resolved_case = str(case_id or fm.get("case_id") or "").strip()
    if not resolved_case:
        if "ctf_cases/" in norm_path or _CASE_STEM_RE.match(path.stem):
            resolved_case = path.stem
        elif "skills/relay/" in norm_path:
            m = _CASE_HEADING_RE.match(heading)
            if m:
                resolved_case = m.group(1)
    resolved_scope = str(fm.get("scope") or scope or "").strip()
    if not resolved_scope:
        if resolved_case:
            resolved_scope = "case"
        elif any(part in norm_path for part in (
            "/vulnerabilities/", "/skills/", "/method_cards/",
            "/protocols/", "/frameworks/", "/knowledge_base/",
        )) or path.name in ("PLAYBOOK.md", "ctf_playbook.md"):
            resolved_scope = "technique"
        elif any(part in norm_path for part in (
            "/tooling/", "/technologies/", "/reconnaissance/",
            "/analysis/", "/cloud/",
        )):
            resolved_scope = "reference"
        else:
            resolved_scope = "general"
    return resolved_scope, resolved_case


def repo_doc(path: Path, category: str, subcategory: str,
             doc_id: str | None = None, *, scope: str | None = None,
             case_id: str | None = None) -> dict | None:
    text = CARDS.read(path)
    if not text.strip():
        return None
    fm, body = parse_frontmatter(text)
    fm_category = str(fm.get("category") or "").strip().lower()
    if fm_category in {"solve", "authoring", "awd", "binary"}:
        category = fm_category
    heading = first_heading(body, "")
    fm_title = str(fm.get("title") or "").strip()
    fm_name = str(fm.get("name") or "").strip()
    title = fm_title or heading or fm_name or path.stem
    doc_id = doc_id or f"{category}/{subcategory}/{path.stem}"
    try:
        source = str(path.relative_to(ROOT))
    except ValueError:
        source = path.name
    resolved_scope, resolved_case = _infer_scope_and_case(
        path, source, heading, fm, scope, case_id
    )
    fm_aliases = [str(x).strip() for x in (fm.get("aliases") or []) if str(x).strip()]
    fm_tags = [str(x).strip() for x in (fm.get("tags") or []) if str(x).strip()]
    merged_tags: list[str] = []
    for item in fm_tags + fm_aliases:
        if item not in merged_tags:
            merged_tags.append(item)
    preamble: list[str] = []
    if fm_aliases:
        preamble.append("Aliases: " + ", ".join(fm_aliases))
    if fm_tags:
        preamble.append("Tags: " + ", ".join(fm_tags))
    fm_desc = str(fm.get("description") or "").strip()
    if fm_desc and fm_desc not in body:
        preamble.append(fm_desc)
    searchable_text = ("\n".join(preamble) + "\n\n" + body.strip()).strip() if preamble else body.strip()
    status_match = re.search(r"<!--\s*status:\s*(verified|inferred|raw)\s*-->", text)
    status = status_match.group(1) if status_match else (
        "verified" if "knowledge/" in source else "inferred")
    return _doc(doc_id, category, subcategory, title, source, searchable_text,
                merged_tags, status, 0.8, scope=resolved_scope, case_id=resolved_case)


def repo_docs(root: Path) -> list[dict]:
    docs = []
    playbook = root / "PLAYBOOK.md"
    if playbook.exists():
        docs.append(repo_doc(playbook, "solve", "playbooks", "solve/playbooks/playbook",
                             scope="technique"))
    ctf_playbook = _knowledge_dir(root) / "ctf_playbook.md"
    if ctf_playbook.exists():
        docs.append(repo_doc(ctf_playbook, "solve", "playbooks", "solve/playbooks/ctf_playbook",
                             scope="technique"))
    ctf_cases_dir = _knowledge_dir(root) / "ctf_cases"
    if ctf_cases_dir.is_dir():
        for path in sorted(ctf_cases_dir.glob("*.md")):
            if path.name.lower() == "readme.md":
                continue
            prefix = path.stem.split("-")[0].upper()
            if prefix in SKIP_CASE_PREFIXES:
                continue
            if prefix == "CVE":
                doc_id = f"authoring/cve/{path.stem}"
                cat, sub = "authoring", "cve"
            else:
                sub = {"CTFARENA": "ctfarena", "XBOW": "xbow", "UPLOADLABS": "uploadlabs",
                       "SQLILABS": "sqlilabs", "GAUNTLET": "gauntlet",
                       "AGENTBENCH": "agentic", "AGENT": "agentic"}.get(prefix, "ctf_cases")
                cat = "solve"
                doc_id = f"{cat}/{sub}/{path.stem}"
            docs.append(repo_doc(path, cat, sub, doc_id, scope="case", case_id=path.stem))
    skills_root = _knowledge_dir(root) / "skills"
    if skills_root.is_dir():
        for path in sorted(skills_root.rglob("*.md")):
            relative = path.relative_to(skills_root)
            parts = list(relative.with_suffix("").parts)
            if path.stem == "SKILL":
                parts = parts[:-1] or ["skill"]
            docs.append(repo_doc(path, "solve", "skills",
                                 "solve/skills/" + "/".join(parts)))
    method_cards_dir = _knowledge_dir(root) / "method_cards"
    if method_cards_dir.is_dir():
        for path in sorted(method_cards_dir.glob("*.md")):
            docs.append(repo_doc(path, "solve", "method_cards", scope="technique"))
    mapping = {
        "vulnerabilities": ("awd", "vulnerabilities", "technique"),
        "protocols": ("awd", "protocols", "technique"),
        "cloud": ("awd", "cloud", "reference"),
        "frameworks": ("awd", "frameworks", "technique"),
        "technologies": ("awd", "technologies", "reference"),
        "tooling": ("awd", "tooling", "reference"),
        "reconnaissance": ("awd", "reconnaissance", "reference"),
        "analysis": ("awd", "analysis", "reference"),
    }
    for subdir, (category, subcategory, default_scope) in mapping.items():
        base = _knowledge_dir(root) / subdir
        if not base.is_dir():
            continue
        for path in sorted(base.glob("*.md")):
            docs.append(repo_doc(path, category, subcategory, scope=default_scope))
    base_categories = {"01-solve": "solve", "02-authoring": "authoring",
                       "03-awd": "awd", "04-binary": "binary"}
    for top, category in base_categories.items():
        top_dir = _knowledge_dir(root) / "knowledge_base" / top
        if not top_dir.is_dir():
            continue
        for path in sorted(top_dir.rglob("*.md")):
            if path.name.lower() in ("readme.md", "template.md"):
                continue
            relative = path.relative_to(top_dir)
            subcategory = relative.parts[0] if len(relative.parts) > 1 else "general"
            doc_id = f"{category}/{subcategory}/{path.stem}"
            docs.append(repo_doc(path, category, subcategory, doc_id, scope="technique"))
    return [doc for doc in docs if doc]


def attack_docs(root: Path, full_path: Path | None = None) -> list[dict]:
    taxonomy_path = _knowledge_dir(root) / "taxonomy" / "attack-v20.0.json"
    taxonomy = json.loads(taxonomy_path.read_text(encoding="utf-8")) \
        if taxonomy_path.exists() else {"tactics": {}, "techniques": {}}
    tactics = taxonomy.get("tactics", {})
    techniques = dict(taxonomy.get("techniques", {}))
    descriptions = {}
    if full_path and full_path.exists():
        try:
            bundle = json.loads(full_path.read_text(encoding="utf-8"))
            for obj in bundle.get("objects", []):
                if obj.get("type") != "attack-pattern" or obj.get("revoked"):
                    continue
                refs = obj.get("external_references", [])
                ref = next((item for item in refs
                            if item.get("source_name") == "mitre-attack"), {})
                tid = ref.get("external_id")
                if tid:
                    descriptions[tid] = obj
                    techniques.setdefault(tid, {
                        "name": obj.get("name", tid),
                        "tactics": [phase.get("phase_name") for phase
                                    in obj.get("kill_chain_phases", [])
                                    if phase.get("kill_chain_name") == "mitre-attack"],
                        "subtechnique_of": None,
                        "deprecated": bool(obj.get("x_mitre_deprecated")),
                    })
        except (OSError, ValueError):
            pass
    source_label = ("knowledge_local/sources/enterprise-attack.json"
                    if descriptions else "harness/knowledge/taxonomy/attack-v20.0.json")
    docs = []
    for tid, item in sorted(techniques.items()):
        if item.get("deprecated"):
            continue
        obj = descriptions.get(tid, {})
        tactic_names = [tactics.get(t, {}).get("name", t) for t in item.get("tactics", [])]
        body = [f"Technique: {tid}", f"Name: {item.get('name', tid)}",
                f"Tactics: {', '.join(tactic_names)}"]
        if item.get("subtechnique_of"):
            body.append(f"Parent: {item['subtechnique_of']}")
        if obj.get("description"):
            body += ["", "## Description", _clean(obj["description"])[:4000]]
        if obj.get("x_mitre_detection"):
            body += ["", "## Detection", _clean(obj["x_mitre_detection"])[:2000]]
        if obj.get("x_mitre_platforms"):
            body += ["", "Platforms: " + ", ".join(obj["x_mitre_platforms"])]
        if obj.get("x_mitre_data_sources"):
            body += ["Data sources: " + ", ".join(obj["x_mitre_data_sources"])]
        body += ["", f"MITRE: https://attack.mitre.org/techniques/{tid.replace('.', '/')}/"]
        docs.append(_doc(f"awd/attack/{tid}", "awd", "attack",
                         f"{tid} {item.get('name', tid)}",
                         source_label,
                         "\n".join(body), tactic_names, "raw", 0.7,
                         scope="reference"))
    for taid, item in sorted(tactics.items()):
        members = [tid for tid, tech in techniques.items()
                   if item.get("shortname") in tech.get("tactics", [])]
        body = [f"Tactic: {taid}", f"Name: {item.get('name', taid)}",
                f"Shortname: {item.get('shortname', '')}", "",
                "Techniques in this tactic:",
                *[f"- {tid} {techniques[tid].get('name', '')}" for tid in members[:120]]]
        docs.append(_doc(f"awd/attack/{taid}", "awd", "attack",
                         f"{taid} {item.get('name', taid)}",
                         source_label,
                         "\n".join(body), [item.get("shortname", "")], "raw", 0.7,
                         scope="reference"))
    return docs


def classification_docs(root: Path) -> list[dict]:
    docs = []
    cwe_path = _knowledge_dir(root) / "taxonomy" / "cwe.json"
    if cwe_path.exists():
        data = json.loads(cwe_path.read_text(encoding="utf-8"))
        for cid, item in sorted(data.get("weaknesses", {}).items()):
            body = [f"Weakness: {cid}", f"Name: {item.get('name', '')}",
                    f"MITRE: https://cwe.mitre.org/data/definitions/{cid.split('-')[-1]}.html"]
            docs.append(_doc(f"binary/cwe/{cid}", "binary", "cwe",
                             f"{cid} {item.get('name', '')}", "harness/knowledge/taxonomy/cwe.json",
                             "\n".join(body), [], "raw", 0.7, scope="reference"))
    capec_path = _knowledge_dir(root) / "taxonomy" / "capec.json"
    if capec_path.exists():
        data = json.loads(capec_path.read_text(encoding="utf-8"))
        for cid, item in sorted(data.get("patterns", {}).items()):
            body = [f"Attack pattern: {cid}", f"Name: {item.get('name', '')}",
                    f"MITRE: https://capec.mitre.org/data/definitions/{cid.split('-')[-1]}.html"]
            docs.append(_doc(f"awd/capec/{cid}", "awd", "capec",
                             f"{cid} {item.get('name', '')}", "harness/knowledge/taxonomy/capec.json",
                             "\n".join(body), [], "raw", 0.7, scope="reference"))
    return docs


def _cve_facts(record: dict) -> tuple[str, str, str, list[str], list[str]]:
    nvd = record.get("nvd") or {}
    osv = record.get("osv") or {}
    descriptions = nvd.get("descriptions") or []
    description = next((item.get("value", "") for item in descriptions
                        if item.get("lang") == "en"), "")
    if not description:
        description = next((item.get("value", "") for item in descriptions), "")
    if not description:
        description = osv.get("details", "")
    metrics = nvd.get("metrics") or {}
    cvss = ""
    for key in ("cvssMetricV31", "cvssMetricV30", "cvssMetricV2"):
        entries = metrics.get(key) or []
        if entries:
            data = entries[0].get("cvssData", {})
            cvss = (f"{data.get('baseScore', '?')} "
                    f"{entries[0].get('baseSeverity', data.get('baseSeverity', ''))} "
                    f"{data.get('vectorString', '')}").strip()
            break
    weaknesses = []
    for weak in nvd.get("weaknesses") or []:
        for item in weak.get("description") or []:
            value = item.get("value")
            if value and value not in weaknesses:
                weaknesses.append(value)
    affected = []
    for config in nvd.get("configurations") or []:
        for node in config.get("nodes") or []:
            for match in node.get("cpeMatch") or []:
                criteria = match.get("criteria")
                if criteria and criteria not in affected:
                    affected.append(criteria)
    return description, cvss, ", ".join(weaknesses), affected[:30], []


def public_cve_docs(cve_dir: Path) -> list[dict]:
    docs = []
    if not cve_dir.is_dir():
        return docs
    for path in sorted(cve_dir.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        cve_id = record.get("id") or path.stem
        nvd = record.get("nvd") or {}
        osv = record.get("osv") or {}
        description, cvss, weaknesses, affected, _ = _cve_facts(record)
        if not description:
            continue
        osv_affected = []
        for item in osv.get("affected") or []:
            package = item.get("package") or {}
            name = package.get("name") or package.get("purl") or ""
            if name and name not in osv_affected:
                osv_affected.append(name)
        references = []
        for item in (nvd.get("references") or [])[:20]:
            if item.get("url"):
                references.append(item["url"])
        for item in (osv.get("references") or [])[:20]:
            if item.get("url") and item["url"] not in references:
                references.append(item["url"])
        facts = [f"CVE: {cve_id}"]
        if cvss:
            facts.append(f"CVSS: {cvss}")
        if weaknesses:
            facts.append(f"CWE: {weaknesses}")
        if affected:
            facts += ["Affected (NVD CPE):", *[f"- {item}" for item in affected[:20]]]
        if osv_affected:
            facts += ["Affected (OSV packages):", *[f"- {item}" for item in osv_affected[:20]]]
        if nvd.get("published"):
            facts.append(f"Published: {nvd['published']}")
        if references:
            facts += ["References:", *[f"- {url}" for url in references[:20]]]
        body = "\n".join(facts + ["", "## Description", description])
        docs.append(_doc(f"binary/cve-public/{cve_id}", "binary", "cve-public",
                         f"{cve_id} public CVE record", str(path),
                         body, weaknesses, "verified", 0.9, scope="reference"))
        design = ("\n".join(facts + [
            "", "## Authoring use",
            "Pin an affected version and keep its fingerprint visible.",
            "Expose only the surface the vulnerability needs; put the flag at a realistic "
            "application path or data row, not in a synthetic file name.",
            "Add a blocked or decoy path that returns a distinct error, and verify it from a "
            "clean instance.",
            "Write the CVE id, product and vulnerability class into the challenge tags so the "
            "solver has a map without guessing.",
            "", "## Description", description]))
        docs.append(_doc(f"authoring/cve-public/{cve_id}", "authoring", "cve-public",
                         f"{cve_id} real-world CVE", str(path),
                         design, weaknesses, "inferred", 0.8, scope="reference"))
    return docs


def build_all(case_root: Path | None, repo_root: Path,
              attack_full: Path | None = None,
              cve_dir: Path | None = None) -> list[dict]:
    docs = []
    docs += repo_docs(repo_root)
    docs += case_docs(case_root)
    docs += attack_docs(repo_root, attack_full)
    docs += classification_docs(repo_root)
    if cve_dir:
        docs += public_cve_docs(cve_dir)
    by_id = {}
    for doc in docs:
        if doc:
            by_id[doc["id"]] = doc
    return list(by_id.values())
