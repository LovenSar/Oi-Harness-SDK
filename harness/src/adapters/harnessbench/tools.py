"""Versioned, bounded file tools for an isolated HarnessBench fixture.

Each workspace belongs to one runner. The runner serializes mutations, owns
its sandbox and provides a separate Python interpreter. No shell fallback.
"""
from __future__ import annotations

import difflib
import hashlib
import ntpath
import os
import re
import shlex
import stat
from pathlib import Path, PureWindowsPath
from threading import RLock
from typing import Callable, Mapping

from pydantic import AfterValidator, ConfigDict, Field
from typing_extensions import Annotated, NotRequired, TypedDict

from oi_core.contracts import MAX_CALLS_PER_RESPONSE, ToolCall, ToolResult
from oi_core.tools import (
    TOOL_SPECS, ToolEffect, ToolInputContract, ToolSpec, validate_tool_call,
)

_PAGE = 7200
# A Python discovery script often prints several small documents plus headers.
# Keep that bounded near the kernel's 16,000-char bulk read cap instead of the
# shorter file preview size, while preserving file-tool previews at _PAGE.
_PYTHON_PAGE = 16000
_TRUNCATED = "\n[output truncated]"
_TRUNCATED_MIDDLE = "\n[output truncated]\n"
_MAX_BYTES = 16 * 1024 * 1024
_READ = dict(read_only=True, parallel_safe=True, effect=ToolEffect.READ,
             retry_safe=True, capabilities=("filesystem.read",), micro_compactable=True)
_WRITE = dict(effect=ToolEffect.WRITE, capabilities=("filesystem.write",))


def _validate_needle(needle: object) -> str:
    if (not isinstance(needle, str) or not needle or "\n" in needle or "\r" in needle
            or len(needle) > 300):
        raise ValueError("Use a nonempty single-line literal up to 300 characters")
    return needle


_FindTextLiteral = Annotated[
    str,
    Field(
        min_length=1,
        max_length=300,
        description="Nonempty single-line literal, not a regular expression.",
        json_schema_extra={"not": {"pattern": r"[\r\n]"}},
    ),
    AfterValidator(_validate_needle),
]
_NonBlankPath = Annotated[
    str,
    Field(min_length=1, pattern=r"\S",
          description="Path containing at least one non-whitespace character."),
]


def _normalize_numeric_compatibility(arguments: Mapping[str, object]
                                      ) -> Mapping[str, object]:
    normalized = dict(arguments)
    for name in ("start_line", "max_chars"):
        value = normalized.get(name)
        if (isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value)
                and int(value) >= 1):
            normalized[name] = int(value)
    return normalized


class _ReadFileInput(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    path: Annotated[str, Field(description="Path of a fixture file.")]
    max_chars: NotRequired[
        Annotated[int, Field(strict=True, ge=1, le=9999999999,
                              description=f"Maximum characters to return, default and cap {_PAGE}.")]
    ]
    start_line: NotRequired[
        Annotated[int, Field(strict=True, ge=1, le=9999999999,
                              description="First line to read (1-based, as in find_text).")]
    ]


class _FindTextInput(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    path: Annotated[str, Field(description="Path of a fixture file.")]
    text: _FindTextLiteral
    start_line: NotRequired[
        Annotated[int, Field(strict=True, ge=1, le=9999999999,
                              description="First line to search (1-based).")]
    ]


class _EditTextInput(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    path: Annotated[str, Field(description="Path of an existing fixture file.")]
    old_text: Annotated[str, Field(description="Unique literal to replace.")]
    new_text: Annotated[str, Field(description="Replacement text.")]
    expected_sha256: NotRequired[
        Annotated[str | None, Field(description="Optional SHA-256 from the latest file tool read.")]
    ]


class _WriteFileInput(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    path: Annotated[str, Field(description="Path of a fixture file.")]
    content: Annotated[str, Field(description="UTF-8 text to write.")]
    expected_sha256: NotRequired[
        Annotated[str | None,
                  Field(description="Optional SHA-256 from the latest file tool read. Use 'missing' only for new files.")]
    ]


class _FindInFilesInput(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    paths: Annotated[
        list[_NonBlankPath], Field(min_length=1, max_length=20,
                         description="One to twenty explicit file paths.")
    ]
    text: _FindTextLiteral


class _RunPythonInput(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    command: Annotated[str, Field(description="Python invocation in the isolated interpreter.")]


class _PathInput(TypedDict):
    __pydantic_config__ = ConfigDict(extra="forbid", strict=True)
    path: Annotated[str, Field(description="Path of an original fixture file.")]


FILE_SPECS = {
    "read_file": ToolSpec(
        "read_file",
        input_contract=ToolInputContract(_ReadFileInput, _normalize_numeric_compatibility),
        **_READ),
    "find_text": ToolSpec(
        "find_text",
        input_contract=ToolInputContract(_FindTextInput, _normalize_numeric_compatibility),
        **_READ),
    "edit_text": ToolSpec("edit_text", input_contract=ToolInputContract(_EditTextInput),
                          **_WRITE),
    "write_file": ToolSpec("write_file", input_contract=ToolInputContract(_WriteFileInput),
                           **_WRITE),
}
BATCH_FILE_SPECS = {
    **FILE_SPECS, "read_files": TOOL_SPECS["read_files"],
    "find_in_files": ToolSpec(
        "find_in_files", input_contract=ToolInputContract(_FindInFilesInput),
        max_output_chars=TOOL_SPECS["read_files"].max_output_chars, **_READ),
}
PYTHON_SPEC = ToolSpec("run_python", input_contract=ToolInputContract(_RunPythonInput),
                       effect=ToolEffect.WRITE,
                       capabilities=("shell.exec", "filesystem.write"),
                       max_output_chars=_PYTHON_PAGE + 1000)
RECYCLE_SPEC = ToolSpec("recycle_file", input_contract=ToolInputContract(_PathInput), **_WRITE)
RECYCLE_GUIDANCE = (
    "Use recycle_file(path) only for an original task copy explicitly requested for removal. "
    "Read it first and leave it unchanged until recycling. Only preapproved copies are eligible."
)
GUIDANCE = (
    "Use exact paths supplied by the task. Use list_dir to discover missing paths. Read before changing existing files. "
    "find_text(path,text,start_line?) finds literal text in one UTF-8 file, with line numbers. "
    "edit_text(path,old_text,new_text) replaces a unique literal, without line numbers. "
    "For long files use find_text and edit_text, never reconstruct from a preview. "
    "write_file creates files or replaces small files you have read in full."
)
PYTHON_GUIDANCE = (
    "Use run_python(command) to execute Python for computation, file processing, and verification. "
    "Choose the tool sequence from the request's goal: use run_python when one Python call can "
    "complete and verify the requested work, and use other file tools when their semantics fit better. "
    "Keep only the output needed to complete or verify the result, because run_python output is truncated. "
    "When the target path is explicit, batch initial directory discovery and required file reads, and do not repeat a successful discovery read. "
    "Send plain Python source only; no markdown fences or surrounding triple quotes. "
    "Verify against the task's stated rules and examples, use small deterministic inputs, "
    "Make validation fail closed: use assertions or raise a nonzero error when any check fails; "
    "never only print a failure and exit successfully. "
    "Do not append any command after a validation test process. Never mask its status with '; echo', cleanup, or reporting commands; use '&&' or 'set -e' before the test, and make the test command the final command. "
    "For numeric functions, include sign-sensitive and fractional boundary cases when the specification permits them. For structured data validators, include independent mutations of required keys, types, and critical values, and assert that each mutation fails. "
    "Avoid timing or stress loops. "
    "Commands can be python file.py, python -c \"...\", or Python source starting with import, from, "
    "print(), open(), a variable assignment, def, a multiline for loop with one loop variable, a "
    "multiline with open(...) as f: block, or try/if/while/class blocks. Only Python is supported; "
    "inside a script, discover files with Python pathlib. "
    "A run_python read does not authorize edit_text or write_file. "
    "A single run_python script that reads, changes, "
    "and verifies a file needs no separate read_file call."
)
_PYTHON_PREFER = " Prefer one run_python call that applies and verifies the request when the tool can complete it directly."
_SOURCE_START = re.compile(
    r"(?:#[^\r\n]*(?:\r?\n|$)[ \t]*)*(?:import\s+\w|from\s+[\w.]+\s+import\b|(?:print|open)\s*\("
    r"|with[ \t]+open[ \t]*\([^\r\n]+\)[ \t]+as[ \t]+[^\W\d]\w*[ \t]*:[ \t]*\r?\n"
    r"|for[ \t]+[^\W\d]\w*[ \t]+in[ \t]+[^\s:][^\r\n]*:[ \t]*\r?\n"
    r"|(?:try|else|finally)[ \t]*:"
    r"|(?:if|elif|while|match)[ \t]+[^\r\n]+:"
    r"|class[ \t]+[^\W\d]\w*[^\r\n]*:"
    r"|[^\W\d]\w*[ \t]*=(?!=)|(?:async[ \t]+)?def[ \t]+[^\W\d]\w*[ \t]*\()"
)
_EDIT_READ = "Use read_file or find_text on the current version first. A run_python read does not count."
_WRITE_READ = "Before replacing an existing file, read it in full with read_file. A run_python read does not count."
_RUN_PYTHON_RECOVERY = (" Or combine the read, change, and verification in one run_python call.")
_EDIT_READ_RUNTIME = _EDIT_READ + _RUN_PYTHON_RECOVERY
_WRITE_READ_RUNTIME = _WRITE_READ + _RUN_PYTHON_RECOVERY
_EXISTS = "File already exists. Use read_file before editing. 'missing' is only for creating a new file."
_STALE = ("Version mismatch. Copy the full sha256 from the latest read_file or write_file output, "
          "or omit expected_sha256 after reading the current file.")
_PARTIAL = "Partial read. Use edit_text or read the entire small file"
_QUOTING = ("Unbalanced quoting or incomplete heredoc. Nothing executed. "
            "Send raw Python source or fix the delimiters.")
_SHELL_UNSUPPORTED = (
    'Shell pipes and redirections are unsupported. Ambiguous command syntax; '
    'use a single quoted python -c command, a Python file with arguments, or '
    'plain Python source.'
)
_SHELL_UNSUPPORTED_LEGACY = (
    "Shell pipes and redirections are unsupported. Run python file.py with "
    "arguments only, or send plain Python source that performs the work in-process."
)
_SHELL_OPERATOR = frozenset({"|", "||", "&"})
_SHELL_REDIRECT = re.compile(r"^[0-9]*(?:>>?|<|>&)")


def fixture_failure_reason(tool: str, status: str, error: object) -> str | None:
    """Project exact, known precondition failures without storing free-form errors."""
    if type(error) is not str:
        return None
    if tool == "run_python" and status == "rejected":
        return {
            PYTHON_GUIDANCE: "python_form",
            _QUOTING: "python_quoting",
            _SHELL_UNSUPPORTED: "python_shell",
            _SHELL_UNSUPPORTED_LEGACY: "python_shell",
        }.get(error)
    if tool not in ("edit_text", "write_file") or status != "failed":
        return None
    if error in ((_EDIT_READ, _EDIT_READ_RUNTIME) if tool == "edit_text"
                 else (_WRITE_READ, _WRITE_READ_RUNTIME)):
        return "read_required"
    if tool == "write_file" and error == _PARTIAL:
        return "partial_read"
    return {_EXISTS: "already_exists", _STALE: "version_mismatch"}.get(error)


BATCH_GUIDANCE = (
    "Choose reading and search tools from the request's goal: use find_in_files(paths,text) for one "
    "case-sensitive literal across explicit files and read_files(paths) for full contents of small "
    "files. Large batches return previews. Check results against the request's stated conditions "
    "and original matching lines, including punctuation inside values. "
    "Group independent work when inputs are ready. Keep dependencies and requested command order. "
    "Verify the saved result against each requested behavior. Combine independent assertions into one "
    "check where practical. Include a normal and an applicable boundary input, and state any assumption "
    "needed to resolve conflicting rules. "
    f"Use at most {MAX_CALLS_PER_RESPONSE} calls in one reply. Continue across as many replies as needed."
)
INDEPENDENT_READ_GUIDANCE = (
    "When a change needs evidence from other files, gather independent inputs in the same reply. "
    "Read known edit targets with read_file or read_files and, alongside that read, use one "
    "read-only run_python call to discover and search the source files. Return only relevant "
    "lines with their paths. A Python lookup does not register an edit target for edit_text "
    "or write_file. Wait for the results before editing. Verify the saved change separately "
    "after a file-tool edit."
)
CONTINUOUS_PYTHON_GUIDANCE = (
    "For a continuing conversation, reuse methods, never prior answers. "
    "Base every change on the current project's own files. "
    "When inputs and operations are known, combine related processing and independent checks "
    "into one run_python call where practical. "
    "Keep required commands intact and in order. Stop on the first failure, "
    "re-open outputs to verify, and report a short check summary."
)


def fixture_catalog(list_dir: ToolSpec, *, python: bool = False,
                    recycle: bool = False, continuous: bool = False) -> tuple[dict, list, str]:
    """Build matching runtime and model schemas for the isolated programming runner."""
    from adapters.model.openai_chat import tool_schemas

    specs = {**BATCH_FILE_SPECS, "list_dir": list_dir}
    guidance = f"{GUIDANCE} {BATCH_GUIDANCE}"
    if python:
        specs[PYTHON_SPEC.name] = PYTHON_SPEC
        if continuous:
            guidance += " " + CONTINUOUS_PYTHON_GUIDANCE
        guidance += " " + PYTHON_GUIDANCE
    if recycle:
        specs[RECYCLE_SPEC.name] = RECYCLE_SPEC
        guidance += " " + RECYCLE_GUIDANCE
    if python:
        guidance += " " + INDEPENDENT_READ_GUIDANCE
    schemas = tool_schemas(specs)
    for entry in schemas:
        fn = entry["function"]
        if fn["name"] == "read_files":
            fn["description"] = ("Read small UTF-8 files with independent versions. Large batches "
                                 "return previews. For exact values across files, prefer find_in_files.")
        elif fn["name"] == "find_in_files":
            fn["description"] = ("Search explicit UTF-8 files for one case-sensitive literal. "
                                 "Return lines with file names and numbers. Continue with find_text.")
        elif fn["name"] == RECYCLE_SPEC.name:
            fn["description"] = RECYCLE_GUIDANCE
        elif fn["name"] == "run_python":
            fn["description"] = PYTHON_GUIDANCE
        elif fn["name"] == "edit_text":
            fn["description"] = "Replace one unique literal in an existing file. " + _EDIT_READ + (_PYTHON_PREFER if python else "")
        elif fn["name"] == "write_file":
            fn["description"] = "Create or replace a UTF-8 file. " + _WRITE_READ + (_PYTHON_PREFER if python else "")
    return specs, schemas, guidance


def _reserved(part: str) -> bool:
    if hasattr(ntpath, "isreserved"):
        return ntpath.isreserved(part)
    return PureWindowsPath(part).is_reserved()


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _check_entry(path: Path, *, directory: bool) -> None:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Links and reparse points are unsupported")
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("Expected a directory")
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Expected a regular file without hard links")


def _positive(value: object) -> int:
    if type(value) not in (str, int) or not str(value).isascii() or not str(value).isdigit():
        raise ValueError("Expected a positive integer")
    if len(str(value)) > 10 or int(value) < 1:
        raise ValueError("Expected a positive integer")
    return int(value)


def _line_offset(text: str, line: int) -> int:
    """Use the LF boundaries of find_text, without materializing a list of lines."""
    if line == 1:
        return 0
    pos, remaining = 0, line - 1
    # Skip dense runs of short lines in blocks, then seek within the last block.
    while remaining > 4096 and pos < len(text):
        end = min(pos + 65536, len(text))
        count = text.count("\n", pos, end)
        if count >= remaining:
            break
        remaining -= count
        pos = end
    for _ in range(remaining):
        pos = text.find("\n", pos) + 1
        if not pos or pos == len(text):
            raise ValueError("start_line is past the last line of the file")
    return pos


def _find(text: str, needle: str, start: int, limit: int = _PAGE) -> tuple[str, bool]:
    _validate_needle(needle)
    # Avoid allocating millions of strings for a large log file.
    pos, number, remaining = 0, 0, limit
    results = []
    has_body = False
    while pos < len(text):
        number += 1
        end = text.find("\n", pos)
        if end < 0:
            end = len(text)
        offset = text.find(needle, pos, end) if number >= start else -1
        if offset >= 0:
            left = max(pos, offset - 120)
            right = min(end, offset + len(needle) + 200)
            snippet = ("…" if left > pos else "") + text[left:right].rstrip("\r")
            line = f"{number}: {snippet}" + ("…" if right < end else "")
            if len(line) + 1 > remaining:
                results.append(f"[more matches, continue with start_line={number}]")
                break
            results.append(line)
            has_body = True
            remaining -= len(line) + 1
        pos = end + 1
    return ("\n".join(results) or "No matching line", has_body)


def _replace(text: str, old: str, new: str) -> str:
    if not old or old == new:
        raise ValueError("Provide a nonempty old_text and a different new_text")
    # Accept LF input for a CRLF file without changing unrelated lines.
    if "\r\n" in text and "\n" not in text.replace("\r\n", ""):
        old, new = (s.replace("\r\n", "\n").replace("\n", "\r\n") for s in (old, new))
    first = text.find(old)
    if first < 0:
        raise ValueError("Literal missing. Use find_text and check whitespace")
    if text.find(old, first + 1) >= 0:
        raise ValueError("Ambiguous literal. Include adjacent text to identify one match")
    if old == new:
        raise ValueError("Replacement would not change the file")
    return text[:first] + new + text[first + len(old):]


class FixtureTools:
    """One instance per private task directory, never shared across tasks."""

    def __init__(self, root: Path, *, allow_write: bool = True,
                 recycler: Callable[[Path], bool] | None = None,
                 recyclable: Mapping[str, str] | None = None) -> None:
        root = Path(root).absolute()
        for folder in (*reversed(root.parents), root):
            _check_entry(folder, directory=True)
        self.root = root.resolve(strict=True)
        self.allow_write = allow_write
        self._seen: dict[Path, tuple[str, bool]] = {}
        self._lock = RLock()
        self._recycler = recycler
        self._grants: dict[Path, tuple[os.stat_result, str]] = {}
        if allow_write and callable(recycler) and recyclable:
            for raw, version in recyclable.items():
                path = self._path(raw, False)
                if not re.fullmatch("[0-9a-f]{64}", version):
                    raise ValueError("Expected the initial fixture SHA-256")
                self._grants[path] = (path.lstat(), version)

    def _path(self, raw: str, create: bool) -> Path:
        parts = raw.replace("\\", "/").split("/")
        if ":" in raw or "\x00" in raw or not raw or raw.startswith(("/", "\\")) or parts[-1] == ".":
            raise ValueError("Use a relative task file")
        if any(p in ("", "..") or (p != "." and p.endswith((" ", ".")))
               or p.casefold() == ".git" or _reserved(p) for p in parts):
            raise ValueError("Unsafe task path")
        path = self.root
        _check_entry(path, directory=True)
        for part in parts[:-1]:
            path /= part
            try:
                _check_entry(path, directory=True)
            except FileNotFoundError:
                if not create:
                    raise
        path /= parts[-1]
        try:
            _check_entry(path, directory=False)
        except FileNotFoundError:
            if not create:
                raise
        return path

    def _missing_hint(self, raw: str) -> str:
        """Name nearby files when a read target is missing, so a guessed name is self-correcting."""
        parts = raw.replace("\\", "/").split("/")
        name, parents = parts[-1], [p for p in parts[:-1] if p not in ("", ".")]
        if any(p == ".." for p in parents):
            return f"Missing file {raw!r}"
        directory = self.root
        try:
            for part in parents:
                directory /= part
                _check_entry(directory, directory=True)
            with os.scandir(directory) as scan:
                entries = sorted(entry.name for entry in scan
                                 if not entry.is_symlink() and not entry.name.startswith("."))
        except (OSError, ValueError):
            return f"Missing file {raw!r}"
        if not entries:
            return f"Missing file {raw!r}. The directory is empty"
        close = difflib.get_close_matches(name, entries, n=3, cutoff=0.5)
        if close:
            shown = ", ".join("/".join((*parents, c)) for c in close)
            return f"Missing file {raw!r}. Similar names: {shown}"
        shown = ", ".join(entries[:8])
        return f"Missing file {raw!r}. Directory has: {shown}" + (" ..." if len(entries) > 8 else "")

    def _view(self, call: ToolCall, path: Path, text: str, version: str, limit: int) -> str:
        args = call.arguments
        if call.name == "read_file":
            size = min(_PAGE, _positive(args.get("max_chars", _PAGE)))
            pos = _line_offset(text, _positive(args.get("start_line", 1)))
            complete = pos == 0 and len(text) <= size
            output = text[pos:pos + size] + ("" if complete else "\n[preview only, use find_text / edit_text]")
            has_body = True
        else:
            complete = False
            output, has_body = _find(text, args["text"], _positive(args.get("start_line", 1)), limit)
        if has_body:
            already_read = self._seen.get(path) == (version, True)
            self._seen[path] = version, complete or already_read
        return f"[sha256={version}]\n{output}"

    def _write_base(self, call: ToolCall, path: Path, exists: bool) -> str:
        """Reject known conflicts before reading bytes. The caller still checks the file."""
        args = call.arguments
        if not exists:
            if args.get("expected_sha256", "missing") != "missing":
                raise ValueError(_STALE)
            if path in self._seen:
                raise ValueError("The previously observed file is missing. Check the task directory")
            return "missing"
        if args.get("expected_sha256") == "missing":
            raise ValueError(_EXISTS)
        observed = self._seen.get(path)
        if observed is None:
            # An explicit digest can diagnose a conflict, but cannot authorize a write.
            if "expected_sha256" in args:
                with path.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != args["expected_sha256"]:
                        raise ValueError(_STALE)
            raise ValueError(_EDIT_READ_RUNTIME if call.name == "edit_text" else _WRITE_READ_RUNTIME)
        version, complete = observed
        if args.get("expected_sha256", version) != version:
            raise ValueError(_STALE)
        if call.name == "write_file" and not complete:
            raise ValueError(_PARTIAL)
        return version

    @staticmethod
    def _change(call: ToolCall, text: str) -> bytes:
        args = call.arguments
        if call.name == "edit_text":
            content = _replace(text, args["old_text"], args["new_text"])
        else:
            content = args["content"]
        result = content.encode("utf-8")
        if len(result) > _MAX_BYTES:
            raise ValueError("Result exceeds the fixture file size limit")
        return result

    def _batch(self, call: ToolCall) -> ToolResult:
        args = dict(call.arguments, tool="read_files")
        search = call.name == "find_in_files"
        if search:
            paths = args.get("paths")
            if (set(call.arguments) != {"paths", "text"} or not isinstance(paths, list)
                    or not all(isinstance(name, str) for name in paths)):
                return ToolResult(call.id, call.name, "", "failed", "Use paths (string array) and text")
            needle = args.pop("text")
            try:
                _validate_needle(needle)
            except ValueError as exc:
                return ToolResult(call.id, call.name, "", "failed", str(exc))
        error = validate_tool_call(args)
        if error:
            return ToolResult(call.id, call.name, "", "failed", error)
        # Allocate a per-file preview *before* observing a version. Never mark a
        # file fully read if its tail is missing from the returned batch.
        paths = args["paths"]
        names = [p["path"] if isinstance(p, dict) else p for p in paths]
        budget = BATCH_FILE_SPECS[call.name].max_output_chars
        available = (budget - sum(map(len, names))) // len(names) - 200
        if available < 1:
            return ToolResult(call.id, call.name, "", "failed", "Use fewer or shorter paths")
        limit = min(available, args.get("max_chars", _PAGE))
        parts, failures = [], 0
        for name in names:
            child = (ToolCall(call.id, "find_text", {"path": name, "text": needle}) if search else
                     ToolCall(call.id, "read_file", {"path": name, "max_chars": limit}))
            result = self._file(child, limit)
            if result.status != "completed":
                failures += 1
            parts.append(f"--- {name}\n{result.output or result.error[:150]}")
        return ToolResult(call.id, call.name, "\n".join(parts),
                          "failed" if failures else "completed",
                          f"{failures} files could not be read" if failures else "")

    def execute(self, call: ToolCall) -> ToolResult:
        if call.name == RECYCLE_SPEC.name:
            with self._lock:
                return self._recycle(call)
        if call.name in ("read_files", "find_in_files"):
            with self._lock:
                return self._batch(call)
        return self._file(call, _PAGE)

    def _recycle(self, call: ToolCall) -> ToolResult:
        """The exclusive workspace owner supplies one-shot grants and a recycle-only backend."""
        raw = call.arguments.get("path")
        refused = ToolResult(call.id, call.name, "", "rejected", "No matching original task copy")
        if (not self.allow_write or not self._grants or self._recycler is None
                or set(call.arguments) != {"path"} or not isinstance(raw, str)):
            return refused
        try:
            path = self._path(raw, False)
            grant = self._grants.get(path)
            if grant is None:
                return refused
            original, version = grant
            current = path.lstat()
            if (not os.path.samestat(original, current) or current.st_size > _MAX_BYTES
                    or _digest(path.read_bytes()) != version):
                return refused
        except (OSError, ValueError):
            return refused
        # Once delegated, no exception or retry can renew permission for this path.
        self._grants.pop(path)
        try:
            confirmed = self._recycler(path)
            try:
                path.lstat()
            except FileNotFoundError:
                if confirmed is True:
                    self._seen.pop(path, None)
                    return ToolResult(call.id, call.name, "Moved the original task copy to the recycle bin")
        except Exception:
            pass
        return ToolResult(call.id, call.name, "", "failed", "Recycling could not be confirmed",
                          side_effect_unknown=True)

    def _file(self, call: ToolCall, limit: int) -> ToolResult:
        spec = FILE_SPECS.get(call.name)
        if not spec or (not spec.read_only and not self.allow_write):
            return ToolResult(call.id, call.name, "", "rejected", "Unsupported or disabled task operation")
        args = call.arguments
        if any(not isinstance(args.get(k), str) for k in spec.required):
            return ToolResult(call.id, call.name, "", "failed", "Required fields must be text")
        writing = False
        try:
            with self._lock:
                path = self._path(args["path"], call.name == "write_file")
                exists = path.exists()
                if exists and path.stat().st_size > _MAX_BYTES:
                    raise ValueError("Only task files up to 16 MiB are supported")
                base = None if spec.read_only else self._write_base(call, path, exists)
                data = path.read_bytes() if exists else b""
                version = _digest(data) if exists else "missing"
                if base is not None and base != version:
                    raise ValueError(_STALE)
                text = data.decode("utf-8")
                if spec.read_only:
                    return ToolResult(call.id, call.name, self._view(call, path, text, version, limit))
                updated = self._change(call, text)
                if not exists:
                    writing = True
                    path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("r+b" if exists else "xb") as stream:
                    if exists and (os.fstat(stream.fileno()).st_nlink != 1 or stream.read() != data):
                        raise ValueError("File changed. Read again")
                    stream.seek(0)
                    writing = True
                    stream.write(updated)
                    stream.truncate()
                digest = _digest(updated)
                self._seen[path] = digest, len(updated.decode("utf-8")) <= _PAGE and (
                    call.name == "write_file" or self._seen.get(path, ("", False))[1])
                return ToolResult(call.id, call.name, f"Updated {len(updated)} bytes [sha256={digest}]")
        except FileNotFoundError:
            error = self._missing_hint(args["path"]) if spec.read_only else "FileNotFoundError"
            return ToolResult(call.id, call.name, "", "failed", error, side_effect_unknown=writing)
        except (OSError, ValueError) as exc:
            error = str(exc) if type(exc) is ValueError else type(exc).__name__
            return ToolResult(call.id, call.name, "", "failed", error, side_effect_unknown=writing)


def _valid_python_quoting(command: str) -> bool:
    """Validate only the outer request. A heredoc body is Python, not POSIX argv."""
    request = command.strip()
    if re.match(r"py(?:thon3?)?(?:\s+-)?\s*<<", request):
        head, _, body = request.partition("\n")
        match = re.fullmatch(r"""py(?:thon3?)?(?:\s+-)?\s*<<\s*(['"]?)(\w+)\1\s*""", head)
        return bool(match and body.endswith("\n" + match[2]))
    try:
        shlex.split(request, posix=True)
    except ValueError:
        return False
    return True


_PYTHON_CHAIN_SEPARATOR_RE = re.compile(
    r"""\\[\s\S]|'[^']*'|"(?:\\[\s\S]|[^"\\])*"|(?P<newline>\r\n|[\r\n])|(?P<operator>&&|;)""",
    re.DOTALL,
)


def _has_incomplete_python_chain(command: str, tokens: list[str]) -> bool:
    if tokens[1:2] == ["-c"]:
        return any(
            match.group("newline") is not None or match.group("operator") is not None
            for match in _PYTHON_CHAIN_SEPARATOR_RE.finditer(command)
        )

    shlex_whitespace = shlex.shlex("", posix=True).whitespace
    separators = []
    for match in _PYTHON_CHAIN_SEPARATOR_RE.finditer(command):
        if match.group("newline") is not None:
            return True

        if match.group("operator") is None:
            continue

        if (
            match.start() == 0
            or command[match.start() - 1] not in shlex_whitespace
            or match.end() == len(command)
            or command[match.end()] not in shlex_whitespace
        ):
            return True

        separators.append(match)

    if not separators:
        return any(token in ("&&", ";") for token in tokens[1:])

    probe_parts = []
    cursor = 0
    for match in separators:
        probe_parts.append(command[cursor:match.start()])
        probe_parts.append("\0")
        cursor = match.end()
    probe_parts.append(command[cursor:])

    probe_tokens = shlex.split("".join(probe_parts), posix=True)
    marker_count = 0
    for index, token in enumerate(probe_tokens):
        if "\0" in token:
            if token != "\0":
                return True
            marker_count += 1
        elif index > 0 and token in ("&&", ";"):
            return True

    if marker_count != len(separators):
        return True

    parsed_separator_count = sum(token in ("&&", ";") for token in tokens[1:])
    return parsed_separator_count != marker_count


def _has_unsupported_shell_syntax(command: str) -> bool:
    """Return whether a command contains shell syntax the Python runner cannot dispatch safely."""
    trimmed = command.strip()
    try:
        tokens = shlex.split(trimmed, posix=True)
    except ValueError:
        return False

    if _has_incomplete_python_chain(trimmed, tokens):
        return True

    checked_tokens = tokens[1:]
    return any(
        token in _SHELL_OPERATOR or _SHELL_REDIRECT.match(token)
        for token in checked_tokens
    )


def _python_diagnostic(body: str) -> tuple[str | None, str]:
    lines = body.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith("Python sandbox limit:"):
            return None, lines[i]
        if lines[i] == "Traceback (most recent call last):":
            error = next(
                (line for line in lines[i + 1:] if line and not line[0].isspace()),
                None,
            )
            return (error.partition(":")[0], error) if error is not None else (None, "")

    tail = body[-512:]
    long_single = len(lines) == 1 and len(body) > 512
    types = (
        r"(PermissionError|FileNotFoundError|OSError|RuntimeError|"
        r"ModuleNotFoundError|SyntaxError|IndentationError|TabError|"
        r"AssertionError|ValueError|TypeError|AttributeError)"
    )
    if long_single:
        if "Python sandbox limit:" in tail:
            return None, tail
        searched = tail
        match = re.search(types + r"(?::|$)", searched)
    else:
        searched = body
        match = re.search(r"(?m)^([A-Za-z_][A-Za-z0-9_]*Error)(?=[:\r\n]|$)", searched)

    if match:
        error = searched[match.start():].splitlines()[0]
        return match.group(1), error
    return None, tail


def run_python(call: ToolCall, sandbox: Callable[[str], tuple[int, str]]) -> ToolResult:
    """Only pass a Python request to the runner's isolated interpreter, never a host shell."""
    command = call.arguments.get("command")
    if call.name != PYTHON_SPEC.name or not isinstance(command, str) or "\x00" in command:
        return ToolResult(call.id, call.name, "", "rejected", PYTHON_GUIDANCE)
    source = command.lstrip()
    if _SOURCE_START.match(source):
        # The fixture interpreter parses a POSIX-style argv. Pass the whole
        # source as one argument. Keep blank lines for diagnostic line numbers,
        # while still accepting whitespace before the first statement.
        prefix = command[:len(command) - len(source)].rstrip(" \t")
        command = "python -c " + shlex.quote(prefix + source)
    elif command.split(maxsplit=1)[:1] not in (["python"], ["python3"], ["py"]):
        return ToolResult(call.id, call.name, "", "rejected", PYTHON_GUIDANCE)
    elif not _valid_python_quoting(command):
        return ToolResult(call.id, call.name, "", "rejected", _QUOTING)
    elif not re.match(r"py(?:thon3?)?(?:\s+-)?\s*<<", source) and _has_unsupported_shell_syntax(command):
        return ToolResult(call.id, call.name, "", "rejected", _SHELL_UNSUPPORTED)
    elif re.match(r"py(?:\s+-)?\s*<<", source):
        # The fixture host recognizes the py alias for argv, but not for heredocs.
        command = "python" + source[2:]
    try:
        rc, body = sandbox(command)
    except Exception as exc:
        return ToolResult(call.id, call.name, "", "failed", type(exc).__name__,
                          side_effect_unknown=True)
    if len(body) <= _PYTHON_PAGE:
        preview = body
    elif rc:
        # The exception and assertion are normally at the end of a traceback.
        # Keep both ends so the failure hint still classifies the real tail.
        half = (_PYTHON_PAGE - len(_TRUNCATED_MIDDLE)) // 2
        preview = body[:half] + _TRUNCATED_MIDDLE + body[-half:]
    else:
        preview = body[:_PYTHON_PAGE - len(_TRUNCATED)] + _TRUNCATED
    if rc:
        # These hints affect feedback only. A failed check is never a pass.
        exception_type, diagnostic = _python_diagnostic(body)
        if exception_type is None and "Python sandbox limit:" in diagnostic:
            hint = ("The script exceeded the interpreter fuel limit, usually from large inputs, "
                    "brute-force loops, or exhaustive mutation suites. Performance remains unverified. "
                    "Reduce input sizes and iteration counts and test only a few small representative "
                    "cases; do not rerun the same workload.")
        elif (
            exception_type == "PermissionError"
            and "This operation is not supported in this benchmark environment" in diagnostic
        ) or (
            exception_type == "FileNotFoundError"
            and re.search(r"\[Errno [0-9]+\] No usable temporary directory found in", diagnostic)
        ):
            hint = ("This sandbox does not support file removal, rename, or temporary directories. "
                    "Check the sandbox capabilities, use a fresh workspace-relative file and leave "
                    "it in place, then rerun one supported in-process check.")
        elif exception_type == "OSError" and "does not support processes" in diagnostic:
            hint = ("This sandbox has no subprocesses, and retrying process creation cannot succeed. "
                    "Import the target module and call its functions in-process, then rerun one "
                    "combined verification script.")
        elif exception_type == "RuntimeError" and "can't start new thread" in diagnostic:
            hint = ("This sandbox cannot start threads. Verify the logic sequentially with small "
                    "deterministic inputs; do not retry thread creation.")
        elif exception_type == "ModuleNotFoundError" and "Standard library module" in diagnostic:
            hint = ("Native extension modules such as sqlite3 are unavailable in this interpreter, "
                    "and retrying the import cannot succeed. Check behavior with a pure-Python test "
                    "or a minimal stub for the missing module, then rerun one in-process check.")
        elif exception_type == "ModuleNotFoundError":
            hint = ("Check the sandbox capabilities. If a script imports sibling modules, add its "
                    "directory to sys.path before importing. Use a supported in-process check or "
                    "report what could not be verified.")
        elif exception_type in ("SyntaxError", "IndentationError", "TabError"):
            hint = ("Syntax error in the submitted script. Send plain Python source without "
                    "markdown fences or surrounding triple quotes, fix the shown line, then "
                    "rerun one combined script.")
        elif exception_type == "AssertionError":
            hint = ("Check the failing input against the task's examples and stated rules. "
                    "Remove any guessed extra expectation or correct the saved result, then "
                    "rerun one combined verification script.")
        else:
            hint = ("Inspect the final exception and any failing input, correct the saved "
                    "result or a wrong expectation, then rerun one combined verification script.")
        guidance = f"Python exited with {rc}. {hint}"
        return ToolResult(call.id, call.name, preview, "failed", guidance,
                          exit_code=rc, model_hint=guidance)
    return ToolResult(call.id, call.name, preview or "exit 0", exit_code=0)
