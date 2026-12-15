"""L2 static & AST architecture guardrail (ratchet-enforced) for Oi-CTF-Harness."""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shlex
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

CORE_SOURCE_DIR = Path("harness/src/oi_core")

FORBIDDEN_OI_CORE_IMPORTS: frozenset[str] = frozenset({
    "adapters",
    "agent_runtime",
    "brain",
    "domains",
    "champion_agent",
    "cortex",
    "tools",
    "harness",
    "http_support",
    "runtime_support",
    "vocabulary",
})

OI_CORE_DOMAIN_LEAK_RE = re.compile(r"\b(?:CHAMPION_|CTFY_|CTF_REPLAN|TPCTF-Agent)")
PLATFORM_SUBMIT_RE = re.compile(r"/api/v1/(?:qa/)?submissions\b")

SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    ".hypothesis",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    "_temp",
    ".imported",
    "archive",
    "backups",
    "knowledge",
    "legacy",
    "node_modules",
    "vendor",
    "verification",
})

# Grandfathered per-file violation caps. Counts may shrink to 0 (cleanup is
# always allowed) but may never exceed the ratcheted max or appear in new files.
RATCHET: dict[str, dict[str, int]] = {
    "oi_core_isolation": {},
    "oi_core_domain_leak": {},
    "agent_runtime_freeze": {
        "harness/src/agent_runtime/contracts.py": 1,
        "harness/src/agent_runtime/domains/capability_router.py": 3,
        "harness/src/agent_runtime/domains/ctf_blackboard.py": 7,
        "harness/src/agent_runtime/domains/ctf_config.py": 12,
        "harness/src/agent_runtime/domains/ctf_context.py": 3,
        "harness/src/agent_runtime/domains/ctf_gateway_reconciliation.py": 2,
        "harness/src/agent_runtime/domains/ctf_journal.py": 3,
        "harness/src/agent_runtime/domains/ctf_model_client.py": 8,
        "harness/src/agent_runtime/domains/ctf_planner.py": 11,
        "harness/src/agent_runtime/domains/ctf_platform/__init__.py": 1,
        "harness/src/agent_runtime/domains/ctf_platform/mailbox.py": 5,
        "harness/src/agent_runtime/domains/ctf_platform/tasks.py": 4,
        "harness/src/agent_runtime/domains/ctf_prompt.py": 22,
        "harness/src/agent_runtime/domains/ctf_reconciliation.py": 4,
        "harness/src/agent_runtime/domains/ctf_result.py": 9,
        "harness/src/agent_runtime/domains/ctf_router/__main__.py": 13,
        "harness/src/agent_runtime/domains/ctf_router/board.py": 4,
        "harness/src/agent_runtime/domains/ctf_router/commander.py": 3,
        "harness/src/agent_runtime/domains/ctf_router/context.py": 11,
        "harness/src/agent_runtime/domains/ctf_router/contracts.py": 19,
        "harness/src/agent_runtime/domains/ctf_router/ctfy.py": 13,
        "harness/src/agent_runtime/domains/ctf_router/handoff.py": 10,
        "harness/src/agent_runtime/domains/ctf_router/import_session.py": 5,
        "harness/src/agent_runtime/domains/ctf_router/platform.py": 11,
        "harness/src/agent_runtime/domains/ctf_router/scheduler.py": 2,
        "harness/src/agent_runtime/domains/ctf_router/stagnation.py": 4,
        "harness/src/agent_runtime/domains/ctf_router/strategy.py": 2,
        "harness/src/agent_runtime/domains/ctf_router/champion_bridge.py": 3,
        "harness/src/agent_runtime/domains/ctf_router/reviewer.py": 3,
        "harness/src/agent_runtime/domains/ctf_router/supervisor.py": 3,
        "harness/src/agent_runtime/domains/ctf_router/supervisor_support.py": 10,
        "harness/src/agent_runtime/domains/ctf_router/verifier.py": 5,
        "harness/src/agent_runtime/domains/ctf_router/watchdog.py": 5,
        "harness/src/agent_runtime/domains/ctf_router/worker.py": 20,
        "harness/src/agent_runtime/domains/ctf_run_adapter.py": 10,
        "harness/src/agent_runtime/domains/ctf_runtime.py": 5,
        "harness/src/agent_runtime/domains/ctf_strategy.py": 5,
        "harness/src/agent_runtime/domains/ctf_submission.py": 5,
        "harness/src/agent_runtime/domains/ctf_tool_calls.py": 18,
        "harness/src/agent_runtime/domains/ctf_tools/_support.py": 3,
        "harness/src/agent_runtime/domains/ctf_tools/browser.py": 17,
        "harness/src/agent_runtime/domains/ctf_tools/files.py": 10,
        "harness/src/agent_runtime/domains/ctf_tools/knowledge.py": 23,
        "harness/src/agent_runtime/domains/ctf_tools/registry.py": 5,
        "harness/src/agent_runtime/domains/ctf_tools/shell.py": 13,
        "harness/src/agent_runtime/domains/programming.py": 6,
    },
    "raw_urlopen_ban": {},
    "raw_sqlite_connect_ban": {
        "harness/src/agent_runtime/domains/ctf_router/board.py": 1,
        "harness/legacy_apps/brain/aovs/store.py": 2,
        "harness/legacy_apps/brain/app.py": 1,
        "harness/src/adapters/ctf/cortex.py": 1,
        "harness/src/oi_core/observability/metrics.py": 1,
        "harness/src/oi_core/observability/trace_stream.py": 1,
        "harness/src/oi_core/storage/_core.py": 1,
        "harness/tools/local_chat_router.py": 6,
        "harness/tools/loop_report.py": 1,
        "harness/tools/offline_acceptance/manuals.py": 2,
        "harness/tools/offline_acceptance/runtime_checks.py": 1,
        "harness/tools/web_chat/sessions.py": 1,
    },
    "no_hardcoded_platform_submit": {
        "harness/src/agent_runtime/domains/ctf_router/ctfy.py": 3,
        "harness/legacy_apps/brain/aovs/ctfy.py": 1,
        "harness/tools/local_chat_platform.py": 1,
        "harness/tools/local_harness.py": 2,
    },
    "ci_and_doc_refs": {},
}

@dataclass(frozen=True)
class Violation:
    """A single guardrail finding with exact file and 1-based line number."""

    rule: str
    path: str
    line: int
    detail: str

    @property
    def location(self) -> str:
        return f"{self.path}:{self.line}"


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


def _parse_ast(path: Path) -> ast.Module:
    return ast.parse(_read_text(path), filename=str(path))


def _iter_py_files(directory: Path, root: Path) -> Iterable[tuple[str, Path]]:
    if not directory.is_dir():
        return
    for current, dirs, filenames in os.walk(directory):
        current_path = Path(current)
        rel_dir = current_path.relative_to(root).as_posix()
        dirs[:] = sorted(
            name
            for name in dirs
            if name not in SKIP_DIRS
            and not (rel_dir in {"docs", "harness/docs"} and name in {"work", "archive"})
        )
        for name in sorted(filenames):
            if not name.endswith(".py"):
                continue
            path = current_path / name
            rel = path.relative_to(root)
            yield rel.as_posix(), path


def _iter_production_py_files(root: Path) -> Iterable[tuple[str, Path]]:
    for rel_posix, path in _iter_py_files(root, root):
        parts = Path(rel_posix).parts
        if parts[0] == "tests" or parts[:4] == ("harness", "legacy_apps", "brain", "tests") or parts[:3] == ("harness", "verification", "tests"):
            continue
        if rel_posix == "harness/tools/arch_guard.py":
            continue
        yield rel_posix, path


def check_oi_core_isolation(root: Path) -> list[Violation]:
    """Forbid top-level imports of outer layers inside `oi_core/`."""
    findings: list[Violation] = []
    files = list(_iter_py_files(root / CORE_SOURCE_DIR, root))
    if not files:
        return [Violation("oi_core_isolation", CORE_SOURCE_DIR.as_posix(), 1,
                          "core source tree missing or empty")]
    for rel, path in files:
        tree = _parse_ast(path)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".", 1)[0]
                    if top in FORBIDDEN_OI_CORE_IMPORTS:
                        findings.append(
                            Violation(
                                "oi_core_isolation",
                                rel,
                                node.lineno,
                                f"forbidden import '{alias.name}'",
                            )
                        )
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                top = node.module.split(".", 1)[0]
                if top in FORBIDDEN_OI_CORE_IMPORTS:
                    findings.append(
                        Violation(
                            "oi_core_isolation",
                            rel,
                            node.lineno,
                            f"forbidden from-import '{node.module}'",
                        )
                    )
    return findings


def check_oi_core_domain_leak(root: Path) -> list[Violation]:
    """Flag domain-specific env/identifier leaks inside `oi_core/`."""
    findings: list[Violation] = []
    files = list(_iter_py_files(root / CORE_SOURCE_DIR, root))
    if not files:
        return [Violation("oi_core_domain_leak", CORE_SOURCE_DIR.as_posix(), 1,
                          "core source tree missing or empty")]
    for rel, path in files:
        for lineno, line in enumerate(_read_text(path).splitlines(), 1):
            for match in OI_CORE_DOMAIN_LEAK_RE.finditer(line):
                findings.append(
                    Violation(
                        "oi_core_domain_leak",
                        rel,
                        lineno,
                        f"domain token '{match.group(0)}'",
                    )
                )
    return findings


def check_agent_runtime_freeze(root: Path) -> list[Violation]:
    """Prevent new top-level definitions inside frozen `agent_runtime/`."""
    findings: list[Violation] = []
    def_types = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    for rel, path in _iter_py_files(root / "harness" / "src" / "agent_runtime", root):
        tree = _parse_ast(path)
        for node in tree.body:
            if isinstance(node, def_types):
                findings.append(
                    Violation(
                        "agent_runtime_freeze",
                        rel,
                        node.lineno,
                        f"top-level {type(node).__name__} '{node.name}'",
                    )
                )
    return findings


def check_raw_urlopen_ban(root: Path) -> list[Violation]:
    """Forbid raw `urlopen(...)` calls in production Python modules."""
    findings: list[Violation] = []
    for rel, path in _iter_production_py_files(root):
        tree = _parse_ast(path)
        urlopen_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "urllib.request":
                for alias in node.names:
                    if alias.name == "urlopen":
                        urlopen_names.add(alias.asname or alias.name)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "urlopen":
                findings.append(
                    Violation("raw_urlopen_ban", rel, node.lineno, "raw .urlopen() call")
                )
            elif isinstance(func, ast.Name) and func.id in urlopen_names:
                findings.append(
                    Violation("raw_urlopen_ban", rel, node.lineno, f"raw {func.id}() call")
                )
    return findings


def check_raw_sqlite_connect_ban(root: Path) -> list[Violation]:
    """Forbid raw `sqlite3.connect(...)` calls in production Python modules."""
    findings: list[Violation] = []
    for rel, path in _iter_production_py_files(root):
        if rel == "harness/src/oi_core/storage/sqlite_util.py":
            continue
        tree = _parse_ast(path)
        sqlite_aliases: set[str] = {"sqlite3"}
        connect_aliases: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "sqlite3" and alias.asname:
                        sqlite_aliases.add(alias.asname)
            elif isinstance(node, ast.ImportFrom) and node.module == "sqlite3":
                for alias in node.names:
                    if alias.name == "connect":
                        connect_aliases.add(alias.asname or alias.name)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "connect"
                and isinstance(func.value, ast.Name)
                and func.value.id in sqlite_aliases
            ):
                findings.append(
                    Violation(
                        "raw_sqlite_connect_ban",
                        rel,
                        node.lineno,
                        f"raw {func.value.id}.connect() call",
                    )
                )
            elif isinstance(func, ast.Name) and func.id in connect_aliases:
                findings.append(
                    Violation(
                        "raw_sqlite_connect_ban",
                        rel,
                        node.lineno,
                        f"raw sqlite3 {func.id}() call",
                    )
                )
    return findings


def check_no_hardcoded_platform_submit(root: Path) -> list[Violation]:
    """Flag hardcoded platform submission endpoints in production Python modules."""
    findings: list[Violation] = []
    for rel, path in _iter_production_py_files(root):
        for lineno, line in enumerate(_read_text(path).splitlines(), 1):
            for match in PLATFORM_SUBMIT_RE.finditer(line):
                findings.append(
                    Violation(
                        "no_hardcoded_platform_submit",
                        rel,
                        lineno,
                        f"hardcoded endpoint '{match.group(0)}'",
                    )
                )
    return findings


def _extract_verify_yml_test_dirs(text: str) -> list[tuple[int, str]]:
    """Extract test directory paths referenced by pytest/unittest commands in verify.yml."""
    refs: list[tuple[int, str]] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Only inspect actual command invocations (`run:` or multiline `run: |` lines),
        # never YAML metadata fields like `name: pytest on ${{ matrix.os }}`.
        if re.match(r"^[A-Za-z0-9_-]+\s*:", stripped) and not stripped.startswith("run:"):
            continue
        cmd_text = re.sub(r"^run:\s*", "", stripped)
        pytest_match = re.search(
            r"(?:^|[;&|]\s*|\bpython\S*\s+-m\s+)pytest\s+(.+)$",
            cmd_text,
        )
        if pytest_match:
            try:
                tokens = shlex.split(pytest_match.group(1))
            except ValueError:
                tokens = pytest_match.group(1).split()
            value_flags = {"-k", "-m", "-c", "-o", "-p", "-n", "--rootdir", "--confcutdir", "--maxfail"}
            skip_next = False
            for tok in tokens:
                if skip_next:
                    skip_next = False
                    continue
                if tok in {"&&", "||", ";", "|"}:
                    break
                if tok in value_flags:
                    skip_next = True
                    continue
                if tok.startswith("-"):
                    continue
                cleaned = tok.rstrip("/")
                if cleaned:
                    refs.append((lineno, cleaned))
        unittest_match = re.search(r"\bunittest\s+discover\b(.*)$", cmd_text)
        if unittest_match:
            try:
                tokens = shlex.split(unittest_match.group(1))
            except ValueError:
                tokens = unittest_match.group(1).split()
            for idx, tok in enumerate(tokens):
                if tok in {"&&", "||", ";", "|"}:
                    break
                if tok == "-s" and idx + 1 < len(tokens):
                    cleaned = tokens[idx + 1].rstrip("/")
                    if cleaned:
                        refs.append((lineno, cleaned))
    return refs


def _extract_validate_py_refs(path: Path) -> tuple[list[tuple[int, str]], list[tuple[int, str]]]:
    """Extract `.cjs` file paths and `brain/aovs/static/*.js` checks from validate.py."""
    tree = _parse_ast(path)
    file_refs: list[tuple[int, str]] = []
    glob_refs: list[tuple[int, str]] = []
    seen_files: set[str] = set()
    syntax_stems: list[tuple[int, str]] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            val = node.value
            if val.endswith(".cjs") and val not in seen_files:
                seen_files.add(val)
                file_refs.append((node.lineno, val))
            elif val.startswith("syntax-") and len(val) > len("syntax-"):
                syntax_stems.append((node.lineno, val[len("syntax-"):]))
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "glob"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "*.js"
        ):
            glob_refs.append((node.lineno, "harness/legacy_apps/brain/aovs/static/*.js"))

    for lineno, stem in syntax_stems:
        js_path = f"harness/legacy_apps/brain/aovs/static/{stem}.js"
        if js_path not in seen_files:
            seen_files.add(js_path)
            file_refs.append((lineno, js_path))

    return file_refs, glob_refs


def check_ci_and_doc_refs(root: Path) -> list[Violation]:
    """Verify CI workflow test directories and validation gate asset paths exist."""
    findings: list[Violation] = []

    verify_rel = ".github/workflows/verify.yml"
    verify_path = root / verify_rel
    if not verify_path.is_file():
        findings.append(
            Violation("ci_and_doc_refs", verify_rel, 1, "missing CI workflow file")
        )
    else:
        for lineno, ref in _extract_verify_yml_test_dirs(_read_text(verify_path)):
            if not (root / ref).exists():
                findings.append(
                    Violation(
                        "ci_and_doc_refs",
                        verify_rel,
                        lineno,
                        f"referenced path does not exist: '{ref}'",
                    )
                )

    validate_rel = "harness/tools/deployment/validate.py"
    validate_path = root / validate_rel
    if not validate_path.is_file():
        findings.append(
            Violation("ci_and_doc_refs", validate_rel, 1, "missing validation script")
        )
    else:
        file_refs, glob_refs = _extract_validate_py_refs(validate_path)
        for lineno, ref in file_refs:
            if not (root / ref).is_file():
                findings.append(
                    Violation(
                        "ci_and_doc_refs",
                        validate_rel,
                        lineno,
                        f"referenced file does not exist: '{ref}'",
                    )
                )
        for lineno, pattern in glob_refs:
            static_dir = root / "harness" / "legacy_apps" / "brain" / "aovs" / "static"
            if not static_dir.is_dir() or not any(static_dir.glob("*.js")):
                findings.append(
                    Violation(
                        "ci_and_doc_refs",
                        validate_rel,
                        lineno,
                        f"glob matched no files: '{pattern}'",
                    )
                )

    return findings


RULES: dict[str, Callable[[Path], list[Violation]]] = {
    "oi_core_isolation": check_oi_core_isolation,
    "oi_core_domain_leak": check_oi_core_domain_leak,
    "agent_runtime_freeze": check_agent_runtime_freeze,
    "raw_urlopen_ban": check_raw_urlopen_ban,
    "raw_sqlite_connect_ban": check_raw_sqlite_connect_ban,
    "no_hardcoded_platform_submit": check_no_hardcoded_platform_submit,
    "ci_and_doc_refs": check_ci_and_doc_refs,
}


def evaluate_repo(
    root: Path,
    *,
    ratchet: dict[str, dict[str, int]] | None = None,
    rules: Iterable[str] | None = None,
) -> dict[str, object]:
    """Run selected rules against `root` and compare counts against `ratchet`."""
    active_ratchet = RATCHET if ratchet is None else ratchet
    selected_rules = list(RULES.keys()) if rules is None else list(rules)

    failing_entries: list[dict[str, object]] = []
    ratcheted_summary: dict[str, dict[str, dict[str, int]]] = {}

    for rule_name in selected_rules:
        if rule_name not in RULES:
            raise KeyError(f"Unknown arch_guard rule: {rule_name}")
        findings = RULES[rule_name](root)
        by_file: dict[str, list[Violation]] = defaultdict(list)
        for item in findings:
            by_file[item.path].append(item)

        rule_ratchet = active_ratchet.get(rule_name, {})
        rule_summary: dict[str, dict[str, int]] = {}
        for rel, cap in sorted(rule_ratchet.items()):
            rule_summary[rel] = {"count": len(by_file.get(rel, [])), "max": cap}
        ratcheted_summary[rule_name] = rule_summary

        for rel in sorted(by_file):
            file_findings = by_file[rel]
            cap = rule_ratchet.get(rel, 0)
            if len(file_findings) > cap:
                for item in file_findings:
                    entry = asdict(item)
                    entry["location"] = item.location
                    entry["count"] = len(file_findings)
                    entry["ratchet_max"] = cap
                    failing_entries.append(entry)

    return {
        "root": str(root),
        "passed": len(failing_entries) == 0,
        "rules_checked": selected_rules,
        "violations": failing_entries,
        "ratcheted": ratcheted_summary,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run L2 architecture ratchet checks.")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parents[2],
        help="Repository root directory.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Emit machine-readable JSON output.",
    )
    parser.add_argument(
        "--rule",
        action="append",
        choices=sorted(RULES),
        help="Run only the named rule (may be repeated).",
    )
    args = parser.parse_args(argv)

    report = evaluate_repo(args.root.resolve(), rules=args.rule)
    if args.json_output:
        print(json.dumps(report, indent=2, sort_keys=False))
    else:
        violations = report["violations"]
        if violations:
            for item in violations:
                print(
                    f"[{item['rule']}] {item['location']}: {item['detail']} "
                    f"(count={item['count']} > ratchet={item['ratchet_max']})"
                )
            print(f"FAIL: {len(violations)} unratcheted violation(s) found.")
        else:
            debt = sum(
                entry["count"]
                for rule_map in report["ratcheted"].values()
                for entry in rule_map.values()
            )
            max_debt = sum(
                entry["max"]
                for rule_map in report["ratcheted"].values()
                for entry in rule_map.values()
            )
            print(
                f"PASS: all {len(report['rules_checked'])} architecture rules passed "
                f"(ratcheted debt {debt}/{max_debt})."
            )
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
