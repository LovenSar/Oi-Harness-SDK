"""knowledge_engine 命令行入口。

子命令：

* ``build``    收集并构建 SQLite 索引
* ``search``   检索知识节点
* ``read``     读取单个节点全文
* ``coverage`` 统计覆盖度
* ``audit``    只读审计源文件（不构建索引）
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from . import taxonomy
from .ingest import audit_sources, collect_nodes
from .query import KnowledgeQuery, coverage, read, search
from .store import KnowledgeStore

from .paths import DEFAULT_INDEX as DEFAULT_INDEX_PATH, knowledge_dir

DEFAULT_INDEX = str(DEFAULT_INDEX_PATH)
COVERAGE_AXES = ("attack", "cwe", "type", "domain", "status")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="knowledge_engine",
        description="共享知识引擎：构建、检索与审计。",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="异常时输出完整 traceback",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build", help="构建知识索引")
    build.add_argument("--root", default=".", help="仓库根目录，默认当前目录")
    build.add_argument("--index", default=None, help="索引文件路径")
    build.add_argument(
        "--no-adapters",
        action="store_true",
        help="只读 knowledge/records 与 mappings，不读适配器源",
    )
    build.add_argument("--json", action="store_true", help="输出 JSON")

    search_parser = subparsers.add_parser("search", help="检索知识节点")
    search_parser.add_argument("query", help="检索词")
    search_parser.add_argument("--type", action="append", default=[], help="节点类型，可重复")
    search_parser.add_argument("--domain", default="", help="知识域")
    search_parser.add_argument("--tag", action="append", default=[], help="标签，可重复")
    search_parser.add_argument("--attack", action="append", default=[], help="ATT&CK 编号，可重复")
    search_parser.add_argument("--cwe", action="append", default=[], help="CWE 编号，可重复")
    search_parser.add_argument("--limit", type=int, default=10, help="返回条数，默认 10")
    search_parser.add_argument("--index", default=DEFAULT_INDEX, help="索引文件路径")
    search_parser.add_argument("--json", action="store_true", help="输出 JSON")

    read_parser = subparsers.add_parser("read", help="读取节点全文")
    read_parser.add_argument("id", help="节点 id")
    read_parser.add_argument("--max-chars", type=int, default=8000, help="最大字符数，默认 8000")
    read_parser.add_argument("--index", default=DEFAULT_INDEX, help="索引文件路径")
    read_parser.add_argument("--json", action="store_true", help="输出 JSON")

    coverage_parser = subparsers.add_parser("coverage", help="统计覆盖度")
    coverage_parser.add_argument("--axis", choices=COVERAGE_AXES, default="attack", help="统计维度")
    coverage_parser.add_argument("--index", default=DEFAULT_INDEX, help="索引文件路径")
    coverage_parser.add_argument("--json", action="store_true", help="输出 JSON")

    audit = subparsers.add_parser("audit", help="只读审计源文件")
    audit.add_argument("--root", default=".", help="仓库根目录，默认当前目录")
    audit.add_argument("--json", action="store_true", help="输出 JSON")

    return parser


def _configure_stdio() -> None:
    """Windows 控制台默认 GBK，统一成 UTF-8 避免中文检索结果乱码。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            continue


def _dump_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _index_path(root: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else root / path


def _open_store(value: str) -> KnowledgeStore:
    return KnowledgeStore.open(Path(value), readonly=True)


def _taxonomy_versions(root: Path) -> dict[str, str]:
    data = taxonomy.load(knowledge_dir(root) / "taxonomy")
    versions = data.get("versions", {})
    return dict(versions) if isinstance(versions, dict) else {}


def _packet_dict(packet: Any) -> dict[str, Any]:
    return {
        "id": packet.id,
        "type": packet.type,
        "title": packet.title,
        "summary": packet.summary,
        "tags": list(packet.tags),
        "status": packet.status,
        "confidence": packet.confidence,
        "taxonomy": dict(packet.taxonomy),
        "evidence_count": packet.evidence_count,
    }


def _report_warnings(errors: list[str], limit: int = 20) -> None:
    if not errors:
        return
    print(f"警告: {len(errors)} 条问题", file=sys.stderr)
    for message in errors[:limit]:
        print(f"  - {message}", file=sys.stderr)
    if len(errors) > limit:
        print(f"  - ... 其余 {len(errors) - limit} 条", file=sys.stderr)


def _cmd_build(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"根目录不存在: {root}")
    index_path = (_index_path(root, args.index) if args.index is not None
                  else knowledge_dir(root) / "index" / "knowledge.sqlite3")
    nodes, edges, report = collect_nodes(
        root,
        knowledge_dir(root),
        include_adapters=not args.no_adapters,
    )

    store = KnowledgeStore.build(nodes, edges, path=index_path)
    try:
        build_meta = store.build_meta()
    finally:
        store.close()

    info = {
        "build_id": build_meta.get("build_id", ""),
        "built_at": build_meta.get("built_at", ""),
        "nodes": len(nodes),
        "edges": len(edges),
        "skipped": report.skipped,
        "redactions": report.redactions,
        "blocked": report.blocked,
        "errors": len(report.errors),
        "taxonomy_version": _taxonomy_versions(root),
        "index": str(index_path),
    }
    info_path = index_path.parent / "build.json"
    info_path.parent.mkdir(parents=True, exist_ok=True)
    info_path.write_text(
        json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    _report_warnings(report.errors)
    if args.json:
        _dump_json(info)
    else:
        print(
            f"构建完成: 节点 {info['nodes']}，边 {info['edges']}，"
            f"跳过 {info['skipped']}，脱敏 {info['redactions']}，"
            f"阻断 {info['blocked']} -> {index_path}"
        )
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    query = KnowledgeQuery(
        text=args.query,
        types=tuple(args.type),
        domains=(args.domain,) if args.domain else (),
        tags=tuple(args.tag),
        attack_ids=tuple(args.attack),
        cwe_ids=tuple(args.cwe),
        limit=args.limit,
    )
    store = _open_store(args.index)
    try:
        packets = search(store, query)
    finally:
        store.close()

    if args.json:
        _dump_json([_packet_dict(packet) for packet in packets])
    elif not packets:
        print("没有匹配结果")
    else:
        for packet in packets:
            print(packet.render(400))
    return 0


def _cmd_read(args: argparse.Namespace) -> int:
    store = _open_store(args.index)
    try:
        text = read(store, args.id, max_chars=args.max_chars)
    finally:
        store.close()

    if not text:
        print(f"未找到节点: {args.id}", file=sys.stderr)
        return 1
    if args.json:
        _dump_json({"id": args.id, "text": text})
    else:
        print(text)
    return 0


def _cmd_coverage(args: argparse.Namespace) -> int:
    store = _open_store(args.index)
    try:
        counts = coverage(store, args.axis)
    finally:
        store.close()

    if args.json:
        _dump_json(counts)
    elif not counts:
        print("（无数据）")
    else:
        for key, total in counts.items():
            print(f"{key}\t{total}")
    return 0


def _cmd_audit(args: argparse.Namespace) -> int:
    root = Path(args.root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"根目录不存在: {root}")
    result = audit_sources(root, knowledge_dir(root))

    if args.json:
        _dump_json(result)
        return 0

    print(f"源文件: {result['files']}")
    print(f"无效记录: {len(result['invalid'])}")
    for message in result["invalid"][:20]:
        print(f"  - {message}")
    print(f"重复 id: {len(result['duplicate_ids'])}")
    for node_id_value in result["duplicate_ids"][:20]:
        print(f"  - {node_id_value}")
    print(f"敏感命中: {len(result['sensitive'])}")
    for hit in result["sensitive"][:20]:
        print(
            f"  - {hit['path']}:{hit['line']} [{hit['kind']}] {hit['preview']}"
        )
    print(f"禁止/私钥文件: {len(result['blocked'])}")
    for path in result["blocked"][:20]:
        print(f"  - {path}")
    return 0


_COMMANDS = {
    "build": _cmd_build,
    "search": _cmd_search,
    "read": _cmd_read,
    "coverage": _cmd_coverage,
    "audit": _cmd_audit,
}


def main(argv: Sequence[str] | None = None) -> int:
    _configure_stdio()
    parser = _build_parser()
    args = parser.parse_args(argv)
    handler = _COMMANDS[args.command]
    try:
        return handler(args)
    except KeyboardInterrupt:
        print("已中断", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - CLI 边界统一转成退出码
        if getattr(args, "debug", False):
            raise
        print(f"错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
