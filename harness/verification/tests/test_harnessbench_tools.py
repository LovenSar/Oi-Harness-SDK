"""Regression checks for the private programming benchmark fixtures."""
from __future__ import annotations

import hashlib
import shlex

import pytest
from hypothesis import given, settings, strategies as st

from adapters.harnessbench.tools import (
    BATCH_FILE_SPECS, FILE_SPECS, PYTHON_SPEC, FixtureTools, _replace, fixture_catalog, run_python,
    fixture_failure_reason,
)
from adapters.model.openai_chat import tool_schemas
from oi_core.contracts import ToolCall
from oi_core.tools import TOOL_SPECS, ToolEffect, ToolSpec


def _run(tools, name, path="core.py", **args):
    return tools.execute(ToolCall("case", name, {"path": path, **args}))


def test_preview_cannot_destroy_long_file(tmp_path):
    path = tmp_path / "core.py"
    before = b"# filler\r\n" * 6000 + b"def calc():\r\n    return 1\r\n# keep\r\n"
    path.write_bytes(before)
    tools = FixtureTools(tmp_path)
    result = _run(tools, "read_file")
    assert "preview only" in result.output and len(result.output) <= 8000
    assert hashlib.sha256(before).hexdigest() in result.output
    assert _run(tools, "write_file", content="tiny").status == "failed"
    found = _run(tools, "find_text", text="calc")
    assert "6001: def calc()" in found.output
    assert _run(tools, "write_file", content="tiny").status == "failed"
    change = _run(tools, "edit_text", old_text="def calc():\n    return 1",
                  new_text="def calc():\n    return 2")
    assert change.status == "completed"
    assert path.read_bytes() == before.replace(b"return 1", b"return 2")
    assert _run(tools, "write_file", content="tiny").status == "failed"


def test_snapshot_and_version_checks(tmp_path):
    path = tmp_path / "core.py"
    path.write_bytes(b"abc")
    tools = FixtureTools(tmp_path)
    assert _run(tools, "write_file", content="a").status == "failed"
    _run(tools, "read_file", max_chars=2)
    assert _run(tools, "write_file", content="tiny").status == "failed"
    _run(tools, "read_file")
    path.write_bytes(b"abcd")
    assert _run(tools, "edit_text", old_text="b", new_text="").status == "failed"
    _run(tools, "read_file")
    assert _run(tools, "write_file", content="new", expected_sha256="missing").status == "failed"
    assert path.read_bytes() == b"abcd"
    assert _run(tools, "edit_text", old_text="b", new_text="").status == "completed"
    assert path.read_bytes() == b"acd"
    assert _run(tools, "write_file", content="final").status == "completed"
    assert path.read_bytes() == b"final"


def test_harnessbench_numeric_strings_pass_runtime_preflight():
    from types import SimpleNamespace
    from oi_core.engine.tools import ToolExecutionMixin

    specs, _, _ = fixture_catalog(ToolSpec("list_dir", ("path",), read_only=True))
    host = SimpleNamespace(tool_specs=specs)
    call = ToolCall("legacy", "read_file", {
        "path": "core.py", "start_line": "301", "max_chars": "12",
    })
    assert ToolExecutionMixin._validated_spec(host, call)[1] is None
    oversized = ToolCall("oversized", "read_file", {
        "path": "core.py", "start_line": 10**11,
    })
    assert ToolExecutionMixin._validated_spec(host, oversized)[1] is not None


def test_fixture_line_read_uses_the_search_number_and_keeps_replacement_guard(tmp_path):
    from types import SimpleNamespace
    from oi_core.engine.tools import ToolExecutionMixin

    specs, schemas, _ = fixture_catalog(ToolSpec("list_dir", ("path",), read_only=True))
    props = next(s["function"]["parameters"]["properties"] for s in schemas
                 if s["function"]["name"] == "read_file")
    assert props["start_line"]["type"] == "integer"
    assert "minimum" not in props["start_line"]
    assert "start_line" not in TOOL_SPECS["read_file"].optional
    call = ToolCall("later", "read_file", {"path": "core.py", "start_line": 301})
    assert ToolExecutionMixin._validated_spec(SimpleNamespace(tool_specs=specs), call)[1] is None
    numeric_compat = ToolCall("legacy", "read_file", {
        "path": "core.py", "start_line": "301", "max_chars": "12"})
    assert ToolExecutionMixin._validated_spec(
        SimpleNamespace(tool_specs=specs), numeric_compat)[1] is None
    assert ToolExecutionMixin._validated_spec(SimpleNamespace(tool_specs=TOOL_SPECS), call)[1]
    path = tmp_path / "core.py"
    source = ("x"*30 + "\r\n")*300 + "目标\r\nend"
    path.write_bytes(source.encode())
    tools = FixtureTools(tmp_path)
    assert "301: 目标" in _run(tools, "find_text", text="目标").output
    result = tools.execute(call)
    assert result.status == "completed" and "目标\r\nend" in result.output
    assert "preview only" in result.output and "xxx" not in result.output
    assert hashlib.sha256(path.read_bytes()).hexdigest() in result.output
    assert _run(tools, "write_file", content="tail only").status == "failed"
    assert _run(tools, "edit_text", old_text="目标", new_text="ok").status == "completed"
    assert path.read_bytes() == source.replace("目标", "ok").encode()


def test_line_read_only_counts_as_complete_from_first_line_of_same_version(tmp_path):
    path = tmp_path / "core.py"
    path.write_bytes(b"a\nb\nc")
    tools = FixtureTools(tmp_path)
    assert "\nb\n[preview only" in _run(tools, "read_file", start_line=2, max_chars=1).output
    assert _run(tools, "write_file", content="lost").status == "failed"
    assert "preview only" not in _run(tools, "read_file", start_line=1).output
    assert _run(tools, "read_file", start_line=3).status == "completed"
    assert _run(tools, "write_file", content="d\ne").status == "completed"
    path.write_bytes(b"changed\nnew")
    assert _run(tools, "read_file", start_line=2).status == "completed"
    assert _run(tools, "write_file", content="lost").status == "failed"
    assert path.read_bytes() == b"changed\nnew"


@pytest.mark.parametrize("line", [False, True, 0, -1, 1.2, None, "", "1.0", "１２", "9"*11, 3, 10**9])
def test_bad_or_past_end_line_read_does_not_register_a_version(tmp_path, line):
    (tmp_path / "core.py").write_bytes(b"x\ny\n")
    tools = FixtureTools(tmp_path)
    assert _run(tools, "read_file", start_line=line).status == "failed"
    assert _run(tools, "edit_text", old_text="y", new_text="z").status == "failed"


@given(st.lists(st.text(alphabet="ab 例\r☃", max_size=30), min_size=1, max_size=60),
       st.integers(1, 65))
@settings(max_examples=100, database=None)
def test_line_offset_matches_newline_boundaries(lines, number):
    from adapters.harnessbench.tools import _line_offset
    text = "\n".join(lines)
    if number > len(lines) or (number > 1 and number == len(lines) and not lines[-1]):
        with pytest.raises(ValueError):
            _line_offset(text, number)
    else:
        assert text[_line_offset(text, number):] == "\n".join(lines[number-1:])


def test_line_read_skips_dense_blocks_and_long_lines():
    from adapters.harnessbench.tools import _line_offset
    text = "\n"*65536 + "界"*131073 + "\n"*65537 + "tail"
    for line in (4097, 65536, 65537, 65538, 131074):
        pos = _line_offset(text, line)
        assert text[pos-1] == "\n" and text.count("\n", 0, pos) == line-1
    with pytest.raises(ValueError):
        _line_offset(text, 10**9)


@pytest.mark.parametrize("name", ["edit_text", "write_file"])
def test_fixture_schema_and_recovery_require_the_current_tool_snapshot(tmp_path, name):
    _, schemas, _ = fixture_catalog(ToolSpec("list_dir", ("path",), read_only=True), python=True)
    fn = next(s["function"] for s in schemas if s["function"]["name"] == name)
    version = fn["parameters"]["properties"]["expected_sha256"]["description"]
    assert ("missing" in version) == (name == "write_file")
    assert "read_file" in fn["description"] and "run_python" in fn["description"]
    path = tmp_path / "core.py"
    path.write_bytes(b"initial")
    tools = FixtureTools(tmp_path)
    args = {"old_text": "initial", "new_text": "changed"} if name == "edit_text" else {"content": "changed"}
    collision = _run(tools, name, expected_sha256="missing", **args)
    assert collision.status == "failed" and "already exists" in collision.error
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    unread = _run(tools, name, expected_sha256=digest, **args)
    assert unread.status == "failed" and "read_file" in unread.error and "run_python" in unread.error
    assert ("find_text" in unread.error) == (name == "edit_text")
    assert path.read_bytes() == b"initial"
    assert _run(tools, "read_file").status == "completed"
    assert _run(tools, name, expected_sha256=digest, **args).status == "completed"
    assert path.read_bytes() == b"changed"


def test_previously_seen_file_disappears(tmp_path):
    tools = FixtureTools(tmp_path)
    path = tmp_path / "core.py"
    path.write_bytes(b"original")
    assert _run(tools, "read_file").status == "completed"
    assert path.resolve() == path and path.lstat().st_nlink == 1
    moved = tmp_path / "preserved.py"
    assert not moved.exists()
    path.rename(moved)
    assert _run(tools, "write_file", content="stale").status == "failed"
    assert not path.exists() and moved.read_bytes() == b"original"


@pytest.mark.parametrize("op,observed,expected,reason", [
    ("edit_text", False, None, "read_required"),
    ("write_file", False, None, "read_required"),
    ("write_file", False, "missing", "already_exists"),
    ("write_file", True, None, "partial_read"),
    ("edit_text", True, "0" * 64, "version_mismatch"),
])
def test_known_write_failures_do_not_open_or_register_file(tmp_path, monkeypatch, op, observed,
                                                            expected, reason):
    path = tmp_path / "core.py"
    path.write_bytes(b"initial")
    tools = FixtureTools(tmp_path)
    if observed:
        assert _run(tools, "read_file", max_chars=2).status == "completed"
    args = {"old_text": "initial", "new_text": "changed"} if op == "edit_text" else {"content": "changed"}
    if expected:
        args["expected_sha256"] = expected
    with monkeypatch.context() as context:
        context.setattr(type(path), "open", lambda *a, **k: pytest.fail("unnecessary file open"))
        result = _run(tools, op, **args)
    assert result.status == "failed" and not result.side_effect_unknown
    assert fixture_failure_reason(op, result.status, result.error) == reason
    if reason == "read_required":
        assert "Or combine the read, change, and verification in one run_python call" in result.error
    assert _run(tools, "write_file", content="blocked").status == "failed"
    assert path.read_bytes() == b"initial"
    assert _run(tools, "read_file").status == "completed"
    assert _run(tools, "write_file", content="now allowed").status == "completed"


@pytest.mark.parametrize("matches", [False, True])
def test_digest_only_checks_version_without_granting_write(tmp_path, monkeypatch, matches):
    path = tmp_path / "core.py"
    path.write_bytes(b"initial")
    tools = FixtureTools(tmp_path)
    digest = hashlib.sha256(b"initial" if matches else b"other").hexdigest()
    with monkeypatch.context() as context:
        context.setattr(type(path), "read_bytes", lambda *a: pytest.fail("unnecessary full copy"))
        result = _run(tools, "write_file", content="bad", expected_sha256=digest)
    reason = "read_required" if matches else "version_mismatch"
    assert fixture_failure_reason("write_file", result.status, result.error) == reason
    assert not result.side_effect_unknown
    assert _run(tools, "edit_text", old_text="a", new_text="A").status == "failed"
    assert path.read_bytes() == b"initial"


def test_expected_sha_omission_null_and_external_version_keep_distinct_meaning(tmp_path):
    from oi_core.tools._core import normalize_tool_arguments, validate_spec_call

    path = tmp_path / "core.py"
    path.write_bytes(b"initial")
    spec = FILE_SPECS["write_file"]
    omitted = {"path": "core.py", "content": "new"}
    explicit_null = {**omitted, "expected_sha256": None}
    assert "expected_sha256" not in normalize_tool_arguments(spec, omitted)
    assert normalize_tool_arguments(spec, explicit_null)["expected_sha256"] is None
    assert validate_spec_call(spec, omitted) is None
    assert validate_spec_call(spec, explicit_null) is None

    tools = FixtureTools(tmp_path)
    missing_digest = _run(tools, "write_file", content="new")
    null_digest = _run(tools, "write_file", content="new", expected_sha256=None)
    assert missing_digest.status == null_digest.status == "failed"
    assert "read_file" in missing_digest.error
    assert "Version mismatch" in null_digest.error
    assert path.read_bytes() == b"initial"

    correct = hashlib.sha256(b"initial").hexdigest()
    supplied_digest = _run(tools, "write_file", content="new", expected_sha256=correct)
    assert supplied_digest.status == "failed" and "read_file" in supplied_digest.error
    assert _run(tools, "read_file").status == "completed"
    path.write_bytes(b"external")
    stale = _run(tools, "write_file", content="new", expected_sha256=correct)
    assert stale.status == "failed" and "Version mismatch" in stale.error
    assert "Copy the full sha256 from the latest read_file or write_file output" in stale.error
    assert "omit expected_sha256" in stale.error
    assert path.read_bytes() == b"external"


@pytest.mark.parametrize("op", ["edit_text", "write_file"])
@pytest.mark.parametrize("explicit", [False, True])
def test_same_size_change_requires_fresh_read(tmp_path, op, explicit):
    path = tmp_path / "core.py"
    path.write_bytes(b"ab")
    tools = FixtureTools(tmp_path)
    _run(tools, "read_file")
    path.write_bytes(b"ac")
    args = {"old_text": "a", "new_text": "A"} if op == "edit_text" else {"content": "new"}
    if explicit:
        args["expected_sha256"] = hashlib.sha256(b"ab").hexdigest()
    changed = _run(tools, op, **args)
    assert fixture_failure_reason(op, changed.status, changed.error) == "version_mismatch"
    assert not changed.side_effect_unknown and path.read_bytes() == b"ac"
    args["expected_sha256"] = hashlib.sha256(b"ac").hexdigest()
    assert _run(tools, op, **args).status == "failed"
    assert _run(tools, "read_file").status == "completed"
    assert _run(tools, op, **args).status == "completed"


def test_change_between_digest_and_write_preserves_external_bytes(tmp_path, monkeypatch):
    path = tmp_path / "core.py"
    path.write_bytes(b"ab")
    tools = FixtureTools(tmp_path)
    assert _run(tools, "read_file").status == "completed"
    original_open = type(path).open

    def concurrent_open(target, mode="r", *args, **kwargs):
        if target == path and mode == "r+b":
            with original_open(path, "wb") as external:
                external.write(b"ac")
        return original_open(target, mode, *args, **kwargs)

    monkeypatch.setattr(type(path), "open", concurrent_open)
    result = _run(tools, "edit_text", old_text="a", new_text="A")
    assert result.status == "failed" and not result.side_effect_unknown
    assert path.read_bytes() == b"ac"


def test_invalid_version_does_not_leave_directories(tmp_path):
    tools = FixtureTools(tmp_path)
    result = _run(tools, "write_file", "new/nested/x", content="x", expected_sha256="a" * 64)
    assert result.status == "failed" and not (tmp_path / "new").exists()


def test_full_read_and_replacement_use_character_count(tmp_path):
    tools = FixtureTools(tmp_path)
    path = tmp_path / "core.py"
    path.write_text("文" * 3000 + "0", encoding="utf8")
    assert "preview only" not in _run(tools, "read_file").output
    assert _run(tools, "edit_text", old_text="0", new_text="1").status == "completed"
    assert _run(tools, "write_file", content="新").status == "completed"
    assert path.read_bytes() == "新".encode()


def test_find_pagination_and_long_line(tmp_path):
    (tmp_path / "core.py").write_text(("z" * 500 + "xyz\n") * 200, encoding="utf8")
    tools = FixtureTools(tmp_path)
    first = _run(tools, "find_text", text="xyz").output
    assert len(first) <= 8000 and "1: …" in first and "xyz" in first
    cursor = first.split("start_line=")[1].split("]")[0]
    second = _run(tools, "find_text", text="xyz", start_line=cursor).output
    assert second.splitlines()[1].startswith(cursor + ": ")
    assert _run(tools, "find_text", text="xyz", start_line=-2).status == "failed"
    assert _run(tools, "find_text", text="").status == "failed"


@pytest.mark.parametrize("raw", ["../x", "/outside", "C:x", "a:stream", ".git/config", "a/../b",
                                 r"\\share\file", "nul.txt", "a./file", "x//y"])
def test_unsafe_paths_rejected(tmp_path, raw):
    assert _run(FixtureTools(tmp_path), "write_file", raw, content="no").status == "failed"
    assert not list(tmp_path.iterdir())


def test_link_disabled_writes_and_new_files(tmp_path):
    tools = FixtureTools(tmp_path)
    new = _run(tools, "write_file", "./lib/x.py", content="hi", expected_sha256="missing")
    assert new.status == "completed"
    path = tmp_path / "lib/x.py"
    assert path.read_bytes() == b"hi"
    ro = FixtureTools(tmp_path, allow_write=False)
    assert _run(ro, "read_file", "lib/x.py").status == "completed"
    assert _run(ro, "edit_text", "lib/x.py", old_text="h", new_text="q").status == "rejected"
    assert _run(ro, "write_file", "lib/x.py", content="no").status == "rejected"
    (tmp_path / "core.py").hardlink_to(path)
    assert _run(tools, "read_file").status == "failed"
    assert _run(tools, "write_file", "lib/x.py", content="no").status == "failed"
    assert path.read_bytes() == b"hi"


def test_missing_read_names_nearby_files(tmp_path):
    folder = tmp_path / "perf_dedup"
    folder.mkdir()
    (folder / "dedup.py").write_text("def dedupe(items): return items\n")
    tools = FixtureTools(tmp_path)
    miss = _run(tools, "read_file", "perf_dedup/dedupe.py")
    assert miss.status == "failed"
    assert "perf_dedup/dedupe.py" in miss.error and "perf_dedup/dedup.py" in miss.error
    batch = tools.execute(ToolCall("r", "read_files", {"paths": ["perf_dedup/dedupe.py"]}))
    assert batch.status == "failed" and "dedup.py" in batch.output
    absent = _run(tools, "read_file", "nowhere/x.py")
    assert absent.status == "failed" and absent.error == "Missing file 'nowhere/x.py'"
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _run(tools, "read_file", "empty/x.py").error == "Missing file 'empty/x.py'. The directory is empty"
    (tmp_path / "notes.txt").write_text("n")
    listed = _run(tools, "read_file", "zzz.py")
    assert listed.status == "failed" and "Directory has: empty, notes.txt, perf_dedup" == listed.error.split(". ", 1)[1]


def test_recycle_is_opt_in_and_preserves_the_approved_copy(tmp_path):
    root = tmp_path / "work"
    root.mkdir()
    path = root / "core.py"
    path.write_bytes(b"original")
    grants = {"core.py": hashlib.sha256(path.read_bytes()).hexdigest()}
    saved = tmp_path / "recovered.py"

    def fake_bin(item):
        assert item == path and not saved.exists()
        item.rename(saved)
        return True

    directory = ToolSpec("list_dir", ("path",), read_only=True)
    plain, _, _ = fixture_catalog(directory)
    assert "recycle_file" not in plain
    assert _run(FixtureTools(root), "recycle_file").status == "rejected"
    ro = FixtureTools(root, allow_write=False, recycler=fake_bin, recyclable=grants)
    assert _run(ro, "recycle_file").status == "rejected"
    tools = FixtureTools(root, recycler=fake_bin, recyclable=grants)
    specs, schemas, instructions = fixture_catalog(directory, recycle=True)
    spec = specs["recycle_file"]
    assert spec.effect is ToolEffect.WRITE and not spec.retry_safe and not spec.parallel_safe
    fn = next(x["function"] for x in schemas if x["function"]["name"] == spec.name)
    assert fn["parameters"]["required"] == ["path"] and spec.name in instructions
    assert _run(tools, "read_file").status == "completed"
    assert _run(tools, "recycle_file", "./core.py").status == "completed"
    assert not path.exists() and saved.read_bytes() == b"original"
    assert _run(tools, "write_file", content="original").status == "completed"
    assert _run(tools, "recycle_file").status == "rejected"


def test_recycle_requires_the_original_unchanged_single_link_file(tmp_path):
    path = tmp_path / "core.py"
    other = tmp_path / "other.py"
    for item in (path, other):
        item.write_bytes(b"original")
    version = hashlib.sha256(path.read_bytes()).hexdigest()
    calls = []
    grants = {"core.py": version}
    tools = FixtureTools(tmp_path, recycler=calls.append, recyclable=grants)
    grants["other.py"] = version
    for raw in ("other.py", "../core.py", "C:core.py", ".", "", None, []):
        assert _run(tools, "recycle_file", raw).status != "completed"
    assert _run(tools, "recycle_file", expected_sha256=version).status != "completed"
    path.write_bytes(b"changed")
    assert _run(tools, "read_file").status == "completed"
    assert _run(tools, "recycle_file").status != "completed"
    path.write_bytes(b"original")
    (tmp_path / "alias.py").hardlink_to(path)
    assert _run(tools, "recycle_file").status != "completed"
    assert calls == [] and path.read_bytes() == other.read_bytes()


def test_recycle_grant_cannot_follow_a_replacement_with_identical_bytes(tmp_path):
    path = tmp_path / "core.py"
    path.write_bytes(b"original")
    calls = []
    tools = FixtureTools(tmp_path, recycler=calls.append,
                         recyclable={"core.py": hashlib.sha256(b"original").hexdigest()})
    preserved = tmp_path / "preserved.py"
    assert path.resolve() == path and path.lstat().st_nlink == 1 and not preserved.exists()
    path.rename(preserved)
    path.write_bytes(b"original")
    assert _run(tools, "recycle_file").status == "rejected" and not calls


@pytest.mark.parametrize("move, reply", [(False, True), (False, "raise"), (True, "raise"),
                                         (True, False), (True, None), (True, 1)])
def test_recycle_never_retries_uncertain_dispatch(tmp_path, move, reply):
    path = tmp_path / "core.py"
    path.write_bytes(b"abc")
    saved = tmp_path / "recovered.py"
    calls = []

    def incomplete(item):
        calls.append(item)
        if move:
            assert item == path and not saved.exists()
            item.rename(saved)
        if reply == "raise":
            raise RuntimeError("private host details")
        return reply

    tools = FixtureTools(tmp_path, recycler=incomplete,
                         recyclable={"core.py": hashlib.sha256(b"abc").hexdigest()})
    result = _run(tools, "recycle_file")
    assert result.status == "failed" and result.side_effect_unknown
    assert "private" not in result.error
    assert _run(tools, "recycle_file").status == "rejected"
    assert calls == [path] and (saved if move else path).read_bytes() == b"abc"


def test_tool_schemas_and_effects():
    schemas = {t["function"]["name"]: t["function"] for t in tool_schemas(FILE_SPECS)}
    assert schemas["edit_text"]["parameters"]["required"] == ["path", "old_text", "new_text"]
    assert FILE_SPECS["find_text"].effect is ToolEffect.READ
    assert FILE_SPECS["edit_text"].effect is ToolEffect.WRITE
    assert not FILE_SPECS["edit_text"].parallel_safe


@pytest.mark.parametrize("needle", ["", "\n", "tail\n", "\r", "tail\r", "x" * 301])
def test_find_text_runtime_rejects_out_of_range_literals(needle):
    from jsonschema import Draft202012Validator
    from oi_core.tools._core import tool_input_json_schema, validate_spec_call

    for spec, arguments in (
        (FILE_SPECS["find_text"], {"path": "core.py", "text": needle}),
        (BATCH_FILE_SPECS["find_in_files"],
         {"paths": ["core.py"], "text": needle}),
    ):
        validator = Draft202012Validator(tool_input_json_schema(spec))
        # 模型侧 schema 不写长度与正则限制，越界输入由运行时契约拦下。
        assert validator.is_valid(arguments)
        assert validate_spec_call(spec, arguments) is not None


def test_find_text_accepts_maximum_length_literal():
    from jsonschema import Draft202012Validator
    from oi_core.tools._core import tool_input_json_schema, validate_spec_call

    needle = "x" * 300
    for spec, arguments in (
        (FILE_SPECS["find_text"], {"path": "core.py", "text": needle}),
        (BATCH_FILE_SPECS["find_in_files"],
         {"paths": ["core.py"], "text": needle}),
    ):
        assert Draft202012Validator(tool_input_json_schema(spec)).is_valid(arguments)
        assert validate_spec_call(spec, arguments) is None


@pytest.mark.parametrize("path", ["", " ", "\t", "\r", "\n"])
def test_find_in_files_runtime_rejects_blank_paths(path):
    from jsonschema import Draft202012Validator
    from oi_core.tools._core import tool_input_json_schema, validate_spec_call

    arguments = {"paths": [path], "text": "needle"}
    schema = tool_input_json_schema(BATCH_FILE_SPECS["find_in_files"])
    assert Draft202012Validator(schema).is_valid(arguments)
    assert validate_spec_call(BATCH_FILE_SPECS["find_in_files"], arguments) is not None


def test_edit_text_accepts_empty_old_text_and_executor_guards_it():
    from jsonschema import Draft202012Validator
    from oi_core.tools._core import tool_input_json_schema, validate_spec_call

    arguments = {"path": "core.py", "old_text": "", "new_text": "replacement"}
    schema = tool_input_json_schema(FILE_SPECS["edit_text"])
    assert Draft202012Validator(schema).is_valid(arguments)
    # 运行时不再拦空 old_text，语义护栏交回执行器。
    assert validate_spec_call(FILE_SPECS["edit_text"], arguments) is None
    with pytest.raises(ValueError, match="nonempty old_text"):
        _replace("body", "", "replacement")


def test_harnessbench_numeric_string_compatibility_matches_typed_contract():
    from oi_core.tools._core import normalize_tool_arguments, validate_spec_call

    cases = (
        ("read_file", {"path": "core.py", "start_line": "301", "max_chars": "12"},
         {"path": "core.py", "start_line": 301, "max_chars": 12}),
        ("find_text", {"path": "core.py", "text": "target", "start_line": "2"},
         {"path": "core.py", "text": "target", "start_line": 2}),
    )
    for name, legacy, normalized in cases:
        spec = FILE_SPECS[name]
        actual = normalize_tool_arguments(spec, legacy)
        assert actual == normalized
        assert validate_spec_call(spec, actual) is None
    assert validate_spec_call(FILE_SPECS["read_file"], {
        "path": "core.py", "start_line": 10**11,
    }) is not None
    schema = tool_schemas({"read_file": FILE_SPECS["read_file"]})[0]["function"]
    assert "maximum" not in schema["parameters"]["properties"]["start_line"]
    assert "maximum" not in schema["parameters"]["properties"]["max_chars"]


def test_expected_sha_contract_preserves_omission_null_and_digest():
    from oi_core.tools._core import normalize_tool_arguments, validate_spec_call

    spec = FILE_SPECS["write_file"]
    digest = "a" * 64
    omitted = {"path": "core.py", "content": "updated"}
    explicit_null = {**omitted, "expected_sha256": None}
    explicit_digest = {**omitted, "expected_sha256": digest}
    assert normalize_tool_arguments(spec, omitted) == omitted
    assert normalize_tool_arguments(spec, explicit_null) == explicit_null
    assert normalize_tool_arguments(spec, explicit_digest) == explicit_digest
    assert all(validate_spec_call(spec, value) is None
               for value in (omitted, explicit_null, explicit_digest))


@pytest.mark.parametrize("old,new", [("", "x"), ("aa", "x"), ("b", "x"), ("a", "a")])
def test_ambiguous_overlapping_missing_or_unchanged_targets(old, new):
    with pytest.raises(ValueError):
        _replace("aaa", old, new)


@given(st.text(alphabet="abc中😀\n "), st.text(alphabet="abc中😀\n "), st.text(alphabet="abc中😀\n "))
@settings(max_examples=100, database=None)
def test_exact_change_preserves_both_sides(left, right, new):
    assert _replace(left + "TARGET" + right, "TARGET", new) == left + new + right


def test_python_uses_only_injected_interpreter():
    commands = []

    def sandbox(command):
        commands.append(command)
        return (1, "trace" * 6000) if len(commands) == 1 else (0, "")

    def run(command):
        return run_python(ToolCall("python", PYTHON_SPEC.name, {"command": command}), sandbox)

    assert run("ls -la").status == "rejected" and not commands
    failed = run("python check.py")
    assert failed.exit_code == 1 and len(failed.output) <= 16000 and "truncated" in failed.output
    assert run("python3 -c 'pass'").status == "completed"
    assert commands == ["python check.py", "python3 -c 'pass'"]


@pytest.mark.parametrize("body", ["", "AssertionError", "x" * 20000 + "PermissionError:",
                                   "Python sandbox limit: timeout"],
                         ids=["empty", "assertion", "truncated", "limit"])
def test_failed_python_check_delivers_one_safe_hint_in_both_model_formats(body):
    from adapters.model.anthropic_messages import AnthropicMessagesAdapter
    from adapters.model.openai_chat import OpenAIChatAdapter
    from oi_core.contracts import ToolResult

    call = ToolCall("check", "run_python", {"command": "python check.py"})
    failed = run_python(call, lambda _: (1, body))
    before = failed.to_payload()
    replayed = ToolResult(**before)
    for cls in (OpenAIChatAdapter, AnthropicMessagesAdapter):
        adapter = cls(base_url="http://unused/v1", model="m")
        history = adapter.format_tool_results([replayed])
        message, = history
        assert message["content"].count(failed.error) == 1
        assert message["content"].endswith(failed.output)
        assert len(message["content"]) <= PYTHON_SPEC.max_output_chars
        if cls is AnthropicMessagesAdapter:
            block, = adapter._payload(history, None, None)["messages"][0]["content"]
            assert block["content"] == message["content"] and block["is_error"] is True
    assert replayed.to_payload() == before and replayed.exit_code == 1
    assert failed.output == body or "truncated" in failed.output


def test_python_preview_keeps_small_document_discovery_dump_bounded():
    call = ToolCall("check", "run_python", {"command": "python check.py"})
    files = [("billing.md", 3337), ("changelog.md", 3385), ("faq.md", 3000),
             ("operations.md", 2818), ("overview.md", 2204), ("pricing.py", 257)]
    body = "".join(f"== {name}\n" + chr(97 + i) * size for i, (name, size) in enumerate(files))
    assert 15000 < len(body) < 16000
    ok = run_python(call, lambda _: (0, body))
    assert ok.status == "completed" and ok.output == body
    failed = run_python(call, lambda _: (1, body + "\nAssertionError"))
    assert failed.output == body + "\nAssertionError" and "truncated" not in failed.output
    big = run_python(call, lambda _: (0, body + "x" * 8000))
    assert len(big.output) <= 16000 and big.output.endswith("[output truncated]")


def test_python_interpreter_interrupt_is_not_success():
    def broken(_):
        raise OSError("must not be exposed")

    r = run_python(ToolCall("python", "run_python", {"command": "python x.py"}), broken)
    assert r.status == "failed" and r.error == "OSError" and r.side_effect_unknown


@pytest.mark.parametrize("command", [
    "python -c \"print('hello')", "python3 'unfinished.py", "py test.py \\",
    "python - <<'PY'\nprint(1)\nEND", "python3 <<PY\nprint(1)", "py - <<'PY'\nprint(1)\nEND",
])
def test_bad_python_quoting_is_rejected_before_dispatch(command):
    result = run_python(ToolCall("r", "run_python", {"command": command}),
                        lambda _: pytest.fail("malformed request reached the interpreter"))
    assert result.status == "rejected" and not result.side_effect_unknown
    assert "quot" in result.error and "hello" not in result.error


@pytest.mark.parametrize("command", [
    "python script.py 2>&1 | head -3 || true",
    "python script.py data.txt > out.txt",
    "python script.py < in.txt",
    "python3 script.py &",
])
def test_shell_operators_in_interpreter_commands_are_rejected(command):
    result = run_python(ToolCall("r", "run_python", {"command": command}),
                        lambda _: pytest.fail("shell syntax reached the interpreter"))
    assert result.status == "rejected" and not result.side_effect_unknown
    assert "Shell pipes and redirections are unsupported" in result.error
    assert fixture_failure_reason("run_python", result.status, result.error) == "python_shell"


def test_quoted_shell_tokens_and_heredoc_are_not_shell_syntax():
    seen = []
    quoted = "python -c \"print('a | b > c')\""
    result = run_python(ToolCall("r", "run_python", {"command": quoted}),
                        lambda command: (seen.append(command) or 0, "ok"))
    assert result.status == "completed" and seen == [quoted]
    heredoc = "python - <<'PY'\nprint('a | b')\nPY"
    result = run_python(ToolCall("r", "run_python", {"command": heredoc}),
                        lambda command: (seen.append(command) or 0, "ok"))
    assert result.status == "completed" and seen == [quoted, heredoc]


@pytest.mark.parametrize("executable", ["python", "python3", "py"])
def test_python_heredoc_body_is_not_an_argv_string(executable):
    seen = []
    command = executable + " - <<'PY'\nprint(\"don't split\")\nPY"
    result = run_python(ToolCall("r", "run_python", {"command": command}),
                        lambda cmd: (seen.append(cmd) or 0, "ok"))
    assert result.status == "completed"
    assert seen == [command if executable != "py" else "python" + command[2:]]


def test_value_error_from_an_invoked_interpreter_requires_reconciliation():
    def executed(_):
        raise ValueError("private diagnostic")

    result = run_python(ToolCall("r", "run_python", {"command": "python test.py"}), executed)
    assert result.status == "failed" and result.error == "ValueError" and result.side_effect_unknown


@pytest.mark.parametrize("source", [
    "import json\nprint(json.dumps({'x': 'hello'}))",
    'from pathlib import Path\nprint(Path("a b").name)',
    "from pathlib import(Path)\nprint(Path('a'))",
    "from math import*\nprint(floor(2.5))",
    """print("don't split ; && $()")""",
    "value = 'abc'\nprint(value * 2)",
    "数据_1={'a': \"don't split; &&\"}\nprint(数据_1)",
    "def add(a, b):\n    return a + b\nprint(add(1, 2))",
    "async def check():\n    return 1",
    "for name in ['one', \"two's\"]:\n    print(name)\n    print('x; &&')",
    "for 编号 in range(2):\r\n    print(编号)\r\n",
    "\r\n \r\nvalue = 42\nprint(value)",
    "# comment before code\nimport json\nprint(1)",
    "# first\n# second\r\nvalue = 1",
    """open("a b.txt", "w").write("don't split this; &&")""",
    "open ('input.csv', encoding='utf-8').read()",
    "with open('items.txt', encoding='utf-8') as stream:\n    print(sum(map(int, stream)))",
    'with open ("file with spaces") as 数据:\r\n    print(数据.read())\r\n',
    "try:\n    print(open('a.txt').read())\nexcept OSError:\n    print('missing')",
    "try: print('ok')\nfinally: pass",
    "if True:\n    print('ok')",
    "while False:\n    print('never')",
    "class Box:\n    value = 1",
])
def test_source_remains_one_interpreter_argument(source):
    commands = []

    def sandbox(command):
        commands.append(shlex.split(command))
        return 0, "done"

    r = run_python(ToolCall("r", "run_python", {"command": source}), sandbox)
    assert r.status == "completed" and commands == [["python", "-c", source]]


@given(st.text(alphabet="a' \n\\\"$;界", max_size=128))
@settings(max_examples=50, database=None)
def test_source_assignments_roundtrip_without_shell_splitting(text):
    code = f"value = {text!r}\nprint(value)"
    commands = []

    def capture(cmd):
        commands.append(shlex.split(cmd))
        return 0, ""

    result = run_python(ToolCall("r", "run_python", {"command": code}), capture)
    assert result.status == "completed" and commands == [["python", "-c", code]]


@given(st.text(alphabet="a' \n\\\"$;界():", max_size=128))
@settings(max_examples=50, database=None)
def test_with_open_source_remains_one_argument(path):
    code = f"with open({path!r}) as stream:\n    print(stream.read())"
    commands = []

    def capture(command):
        commands.append(shlex.split(command))
        return 0, ""

    result = run_python(ToolCall("r", "run_python", {"command": code}), capture)
    assert result.status == "completed" and commands == [["python", "-c", code]]


@pytest.mark.parametrize("source", ["ls -la", "echo hi", "pythonish", "printable", "import x\x00",
                                    "x == 1", "1name = 3", "definitely", "def f", "echo x=5",
                                    "open file.txt", "opener(file)", "open('x')\x00",
                                    "with opener('x') as f:\n    pass", "with open('x') as f\n    pass",
                                    "with open('x') as 1f:\n    pass", "with open('x') as f:\n    print('\x00')",
                                    "for x in a b; do echo x; done", "for i in []\n    pass",
                                    "for x in :\n    pass", "for item in []:\n    print('\x00')"])
def test_unknown_interpreter_forms_are_rejected(source):
    r = run_python(ToolCall("r", "run_python", {"command": source}),
                   lambda _: pytest.fail("unexpected interpreter call"))
    assert r.status == "rejected"


@pytest.mark.parametrize("tail,hint", [
    ("Python sandbox limit: fuel exhausted", "unverified"),
    ("Python sandbox limit: fuel exhausted", "do not rerun the same workload"),
    ("Python sandbox limit: fuel exhausted", "exhaustive mutation suites"),
    ("AssertionError: boundary mismatch", "failing input"),
    ("ModuleNotFoundError: unavailable", "sandbox capabilities"),
    ("ModuleNotFoundError: unavailable", "add its directory to sys.path"),
    ("ModuleNotFoundError: Standard library module '_sqlite3' was not found",
     "retrying the import cannot succeed"),
    ("OSError: [Errno 58] wasi does not support processes.", "no subprocesses"),
    ("RuntimeError: can't start new thread", "cannot start threads"),
    ("PermissionError: This operation is not supported in this benchmark environment",
     "does not support file removal, rename, or temporary directories"),
    ("FileNotFoundError: [Errno 44] No usable temporary directory found in ['/tmp', '/var/tmp']",
     "fresh workspace-relative file"),
    ("SyntaxError: unexpected EOF while parsing", "without markdown fences or surrounding triple quotes"),
])
def test_large_python_failure_preserves_last_diagnostic(tail, hint):
    call = ToolCall("check", "run_python", {"command": "python check.py"})
    r = run_python(call, lambda _: (1, "header" + "x" * 20000 + tail))
    assert r.status == "failed" and r.exit_code == 1
    assert r.output.startswith("header") and r.output.endswith(tail) and len(r.output) <= 16000
    assert hint in r.error


def test_declared_arrays_match_provider_schemas_and_accept_nested_arguments():
    from adapters.model.anthropic_messages import AnthropicMessagesAdapter
    from adapters.model.openai_chat import OpenAIChatAdapter
    from oi_core.tools._core import validate_spec_call

    spec = ToolSpec("convert", ("rows",), ("columns",), array_fields=("rows", "columns"))
    schema = tool_schemas({spec.name: spec})[0]
    params = schema["function"]["parameters"]
    assert params["required"] == ["rows"]
    assert params["properties"]["rows"] == {"type": "array", "items": {}}
    assert params["properties"]["columns"] == params["properties"]["rows"]
    adapter = AnthropicMessagesAdapter(base_url="http://mock.invalid/v1", model="m",
                                       tool_specs={spec.name: spec})
    assert adapter._anthropic_tools()[0]["input_schema"] == params
    call, = OpenAIChatAdapter._parse_tool_calls([{
        "id": "a", "function": {"name": "convert", "arguments": '{"rows":[["A","B"]]}'}}])
    assert call.arguments["rows"] == [["A", "B"]]
    assert validate_spec_call(spec, call.arguments) is None
    mixed = ToolSpec("convert", ("rows", "timeout"), array_fields=("rows",))
    fields = tool_schemas({"convert": mixed})[0]["function"]["parameters"]["properties"]
    assert fields["timeout"] == {"type": "string"}
    assert validate_spec_call(mixed, {"rows": [], "timeout": "short"}) is None
    built_in = tool_schemas({"read_file": TOOL_SPECS["read_file"]})[0]["function"]
    assert built_in["parameters"]["properties"]["max_chars"]["type"] == "integer"


def test_matching_batch_schemas_do_not_register_an_interpreter_by_default():
    directory = ToolSpec("list_dir", ("path",), read_only=True)
    specs, schemas, _ = fixture_catalog(directory)
    functions = {s["function"]["name"]: s["function"] for s in schemas}
    assert specs.keys() == functions.keys() and "run_python" not in specs
    assert specs["read_files"] is TOOL_SPECS["read_files"]
    paths = functions["read_files"]["parameters"]["properties"]["paths"]
    assert paths["type"] == "array"
    assert {item.get("type") for item in paths["items"]["anyOf"]} == {"string", None}
    specs, schemas, guide = fixture_catalog(directory, python=True)
    assert PYTHON_SPEC.name in specs and "run_python" in guide
    assert "Shell command" not in str(schemas)


@pytest.mark.parametrize("continuous", [False, True])
@pytest.mark.parametrize("recycle", [False, True])
def test_independent_reads_hint_only_when_python_is_available(continuous, recycle):
    directory = ToolSpec("list_dir", ("path",), read_only=True)
    options = dict(recycle=recycle, continuous=continuous)
    _, _, plain = fixture_catalog(directory, **options)
    _, _, guide = fixture_catalog(directory, python=True, **options)
    assert "gather independent inputs" not in plain
    assert guide.count("gather independent inputs") == 1
    assert "Python lookup does not register an edit target" in guide
    assert "Wait for the results before editing" in guide
    assert "Verify the saved change separately" in guide


def test_python_guidance_is_generic_and_input_independent():
    directory = ToolSpec("list_dir", ("path",), read_only=True)
    _, _, plain = fixture_catalog(directory)
    _, schemas, guide = fixture_catalog(directory, python=True)
    run = next(s["function"] for s in schemas if s["function"]["name"] == "run_python")
    assert run["description"].startswith(
        "Use run_python(command) to execute Python for computation, file processing, and verification.")
    assert "Choose the tool sequence from the request's goal" in run["description"]
    assert "use other file tools when their semantics fit better" in run["description"]
    assert "Keep only the output needed to complete or verify the result" in guide
    assert "run_python output is truncated" in guide
    assert "Verify against the task's stated rules and examples, use small deterministic inputs" in guide
    assert "Make validation fail closed" in guide
    assert "never only print a failure and exit successfully" in guide
    assert "Do not append any command after a validation test process" in guide
    assert "independent mutations of required keys, types, and critical values" in guide
    assert "Avoid timing or stress loops" in guide
    assert "Call list_dir only when a path is unknown" not in guide
    assert "edit_text and write_file require a prior read_file or find_text call" not in guide
    assert "A run_python read does not authorize edit_text or write_file" in guide
    assert "A single run_python script that reads, changes, and verifies a file needs no separate read_file call" in guide
    assert "reads a file before writing it needs no separate" not in guide
    assert "Verify the saved change separately after a file-tool edit" in guide
    for forbidden in (
        "documentation", "decimal numbers", "sentence regex", "small tasks",
        "when the task names the files", "one discovery script",
        "do not spend separate replies",
    ):
        assert forbidden not in guide.lower()
    assert "rerun one combined verification script" in run_python(
        ToolCall("check", "run_python", {"command": "python check.py"}), lambda _: (1, "AssertionError")).error
    assert "Check the failing input" in run_python(
        ToolCall("check", "run_python", {"command": "python check.py"}),
        lambda _: (1, "AssertionError: boundary mismatch")).error
    assert "Syntax error in the submitted script" in run_python(
        ToolCall("check", "run_python", {"command": "python check.py"}),
        lambda _: (1, "SyntaxError: invalid syntax")).error
    for name in ("edit_text", "write_file"):
        fn = next(s["function"] for s in schemas if s["function"]["name"] == name)
        assert "Prefer one run_python call that applies and verifies the request" in fn["description"]
    _, plain_schemas, _ = fixture_catalog(directory)
    for name in ("edit_text", "write_file"):
        fn = next(s["function"] for s in plain_schemas if s["function"]["name"] == name)
        assert "Prefer one run_python call" not in fn["description"]


def test_search_scans_beyond_batch_previews_without_authorizing_full_replacement(tmp_path):
    tools = FixtureTools(tmp_path)
    names = ["notes.md", "version.md", "other.md"]
    for name in names:
        suffix = "release [2] = 1.85" if name == "version.md" else "release 2 = 1"
        (tmp_path / name).write_text("filler\n"*2000 + suffix, encoding="utf8")
    preview = tools.execute(ToolCall("p", "read_files", {"paths": names}))
    assert "1.85" not in preview.output
    result = tools.execute(ToolCall("s", "find_in_files", {"paths": names, "text": "[2]"}))
    assert result.status == "completed" and result.output.count("No matching line") == 2
    assert "--- version.md" in result.output and "2001: release [2] = 1.85" in result.output
    assert result.output.count("[sha256=") == 3
    assert _run(tools, "write_file", "version.md", content="cut").status == "failed"
    (tmp_path / "version.md").write_text("release [2] = 1.85", encoding="utf8")
    stale = _run(tools, "edit_text", "version.md", old_text="1.85", new_text="1.90")
    assert stale.status == "failed"


def test_search_is_bounded_and_resumable_per_file(tmp_path):
    names = [f"{i}.txt" for i in range(20)]
    for name in names:
        (tmp_path / name).write_text(("abc" + "x"*500 + "\n") * 40, encoding="utf8")
    tools = FixtureTools(tmp_path, allow_write=False)
    result = tools.execute(ToolCall("s", "find_in_files", {"paths": names, "text": "abc"}))
    assert result.status == "completed"
    assert len(result.output) <= BATCH_FILE_SPECS["find_in_files"].max_output_chars
    assert result.output.count("[more matches") == len(names) and "--- 19.txt" in result.output
    cursor = result.output.split("start_line=")[1].split("]")[0]
    later = _run(tools, "find_text", "0.txt", text="abc", start_line=cursor)
    assert int(cursor) > 1 and later.output.splitlines()[1].startswith(cursor + ": ")


def test_batch_search_restricts_input_and_preserves_independent_failures(tmp_path):
    (tmp_path / "good").write_bytes(b"sample")
    tools = FixtureTools(tmp_path)
    def search(paths, text="sample"):
        return tools.execute(ToolCall("s", "find_in_files", {"paths": paths, "text": text}))
    for invalid in ([], ["good"]*21, "good", [{}], [None], [1], [{"path": "good"}]):
        assert search(invalid).status == "failed"
    for invalid in ("", "abc\ndef", "x"*301, None, True):
        assert search(["good"], invalid).status == "failed"
    mixed = search(["good", "../outside", "notfound", ".git/config"])
    assert mixed.status == "failed" and "1: sample" in mixed.output
    assert "3 files" in mixed.error
    assert search(["good"*6000]).status == "failed"


def test_search_is_optional_fixture_tool_with_literal_array_schema():
    specs, schemas, guide = fixture_catalog(ToolSpec("list_dir", ("path",), read_only=True))
    spec = specs["find_in_files"]
    assert spec.read_only and spec.parallel_safe and spec.retry_safe and spec.effect == ToolEffect.READ
    assert "find_in_files" in guide and spec.array_fields == ("paths",)
    params = next(s["function"]["parameters"] for s in schemas if s["function"]["name"] == spec.name)
    assert set(params["required"]) == {"paths", "text"}
    paths = params["properties"]["paths"]
    assert paths["type"] == "array" and paths["items"]["type"] == "string"
    assert "minItems" not in paths and "maxItems" not in paths
    assert "maxLength" not in params["properties"]["text"]


@pytest.mark.parametrize("python", [False, True])
def test_extraction_guidance_links_previews_to_original_lines(python):
    _, schemas, guide = fixture_catalog(ToolSpec("list_dir", ("path",), read_only=True), python=python)
    read = next(s["function"] for s in schemas if s["function"]["name"] == "read_files")
    assert "previews" in read["description"] and "find_in_files" in read["description"]
    assert "original matching lines" in guide and "punctuation inside values" in guide


@pytest.mark.parametrize("python", [False, True])
@pytest.mark.parametrize("recycle", [False, True])
def test_continuous_guidance_is_local_to_the_python_session(python, recycle):
    entry = ToolSpec("list_dir", ("path",), read_only=True)
    options = dict(python=python, recycle=recycle)
    default = fixture_catalog(entry, **options)
    specs, schemas, guide = fixture_catalog(entry, continuous=True, **options)
    assert (specs, schemas) == default[:2]
    assert fixture_catalog(entry, **options) == default
    assert fixture_catalog(entry, continuous=False, **options) == default
    if not python:
        assert guide == default[2]
        return
    before, marker, after = default[2].partition("Use run_python(command)")
    assert marker and guide.startswith(before) and guide.endswith(marker + after)
    assert "reuse methods, never prior answers" in guide and "reuse methods" not in default[2]
    assert "independent checks" in guide and "Keep required commands intact and in order" in guide
    assert "Stop on the first failure" in guide and "re-open outputs to verify" in guide


def test_batched_files_preserve_individual_write_guards(tmp_path):
    names = [f"part{i}.py" for i in range(20)]
    for idx, name in enumerate(names):
        (tmp_path / name).write_bytes(b"z" * (5000 if idx else 3))
    tools = FixtureTools(tmp_path)
    response = tools.execute(ToolCall("r", "read_files", {"paths": names}))
    assert response.status == "completed"
    assert len(response.output) <= TOOL_SPECS["read_files"].max_output_chars
    assert response.output.count("[sha256=") == 20
    assert response.output.count("preview only") == 19
    assert _run(tools, "write_file", names[0], content="new").status == "completed"
    assert _run(tools, "write_file", names[-1], content="new").status == "failed"
    assert (tmp_path / names[-1]).stat().st_size == 5000


def test_batch_handles_bad_paths_without_authorizing_unread_files(tmp_path):
    (tmp_path / "core.py").write_bytes(b"abc")
    tools = FixtureTools(tmp_path)
    for invalid in [[], ["core.py"] * 21, [1]]:
        assert tools.execute(ToolCall("r", "read_files", {"paths": invalid})).status == "failed"
    assert _run(tools, "write_file", content="blocked").status == "failed"
    mixed = tools.execute(ToolCall("r", "read_files", {"paths": ["core.py", "../outside"]}))
    assert mixed.status == "failed" and "abc" in mixed.output and "Unsafe" in mixed.output
    assert (tmp_path / "core.py").read_bytes() == b"abc"


def test_catalog_dispatch_and_stale_batch_snapshot(tmp_path):
    tools = FixtureTools(tmp_path)
    specs, _, _ = fixture_catalog(ToolSpec("list_dir", ("path",), read_only=True))
    assert set(specs) - {"list_dir"} == set(BATCH_FILE_SPECS)
    path = tmp_path / "core.py"
    path.write_bytes(b"old")
    dispatch = {name: tools.execute for name in specs if name in BATCH_FILE_SPECS}
    result = dispatch["read_files"](ToolCall("r", "read_files", {"paths": ["core.py"]}))
    assert result.status == "completed" and "old" in result.output
    path.write_bytes(b"changed")
    write = ToolCall("w", "write_file", {"path": "core.py", "content": "new"})
    assert dispatch["write_file"](write).status == "failed"
    assert path.read_bytes() == b"changed"


def test_successful_python_patch_allows_retry_with_new_diagnostic():
    from oi_core.contracts import ModelResponse, RunStatus, ToolResult
    from oi_core.engine.runtime import AgentRuntime
    from oi_core.policy import AllowAllPolicy

    script = [
        [ToolCall("c1", "run_python", {"command": "python check.py"})],
        [ToolCall("c2", "run_python", {"command": "python patch.py"})],
        [ToolCall("c3", "run_python", {"command": "python check.py"})],
        [],
    ]
    failures = iter([
        ToolResult("c1", "run_python", "AssertionError: A", status="failed",
                   error="Python exited with 1", exit_code=1),
        ToolResult("c3", "run_python", "AssertionError: B", status="failed",
                   error="Python exited with 1", exit_code=1),
    ])

    class Executor:
        def execute(self, call):
            if call.id == "c2":
                return ToolResult(call.id, call.name, "patched", exit_code=0)
            return next(failures)

    class Model:
        output_token_limit = 100

        def __init__(self):
            self.calls = 0

        def estimate_request_tokens(self, messages, output_tokens=0):
            return 10

        def complete(self, messages):
            return self.complete_with_context(messages, None)

        def complete_with_context(self, messages, request_context):
            self.calls += 1
            calls = tuple(script[self.calls - 1])
            if request_context is not None and request_context.reserve_attempt:
                request_context.reserve_attempt()
            return ModelResponse(text="" if calls else "done", tool_calls=calls,
                                 history_items=({"role": "assistant", "content": ""},))

        def format_tool_results(self, results):
            return ({"role": "user", "content": "result"},)

    model = Model()
    runtime = AgentRuntime(model, Executor(), [], policy=AllowAllPolicy(),
                           tool_specs={PYTHON_SPEC.name: PYTHON_SPEC}, max_turns=4)
    result = runtime.run()
    assert result.status == RunStatus.COMPLETED
    assert model.calls == 4
