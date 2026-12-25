import pytest

from adapters.harnessbench.tools import FixtureTools, fixture_failure_reason
from oi_core.contracts import ToolCall


def execute(tools, name, **arguments):
    return tools.execute(ToolCall("test", name, arguments))


def reason(result):
    return fixture_failure_reason(result.name, result.status, result.error)


def edit(tools, old_text, new_text):
    return execute(tools, "edit_text", path="one.txt", old_text=old_text, new_text=new_text)


@pytest.mark.parametrize(("query", "start"), [("absent", 1), ("target", 2)])
def test_search_without_body_does_not_authorize_edit(tmp_path, query, start):
    tools = FixtureTools(tmp_path)
    original = "target\nother\n"
    (tmp_path / "one.txt").write_text(original, encoding="utf-8")

    result = execute(tools, "find_text", path="one.txt", text=query, start_line=start)
    assert result.output.endswith("No matching line")
    rejected = edit(tools, "target", "changed")
    assert rejected.status == "failed"
    assert reason(rejected) == "read_required"
    assert (tmp_path / "one.txt").read_text(encoding="utf-8") == original


def test_complete_read_survives_miss(tmp_path):
    tools = FixtureTools(tmp_path)
    original = "target\nother\n"
    (tmp_path / "one.txt").write_text(original, encoding="utf-8")

    assert execute(tools, "read_file", path="one.txt").status == "completed"
    assert execute(tools, "find_text", path="one.txt", text="absent").status == "completed"
    result = execute(tools, "write_file", path="one.txt", content="replacement\n")
    assert result.status == "completed"
    assert (tmp_path / "one.txt").read_text(encoding="utf-8") == "replacement\n"


def test_miss_after_external_change_does_not_refresh_old_version(tmp_path):
    tools = FixtureTools(tmp_path)
    original = "target\n"
    path = tmp_path / "one.txt"
    path.write_text(original, encoding="utf-8")

    assert execute(tools, "read_file", path="one.txt").status == "completed"
    external = original + "external\n"
    path.write_text(external, encoding="utf-8")
    assert execute(tools, "find_text", path="one.txt", text="absent").status == "completed"
    rejected = edit(tools, original, "changed\n")
    assert rejected.status == "failed"
    assert reason(rejected) == "version_mismatch"
    assert path.read_text(encoding="utf-8") == external


def test_batch_search_records_each_file_independently(tmp_path):
    tools = FixtureTools(tmp_path)
    hit = "needle\nkeep\n"
    miss = "unrelated\n"
    (tmp_path / "hit.txt").write_text(hit, encoding="utf-8")
    (tmp_path / "miss.txt").write_text(miss, encoding="utf-8")

    result = execute(tools, "find_in_files", paths=["hit.txt", "miss.txt"], text="needle")
    assert "needle" in result.output
    assert "No matching line" in result.output

    rejected = execute(tools, "write_file", path="hit.txt", content="replacement\n")
    assert rejected.status == "failed"
    assert reason(rejected) == "partial_read"
    rejected = execute(tools, "edit_text", path="miss.txt", old_text="unrelated", new_text="changed")
    assert rejected.status == "failed"
    assert reason(rejected) == "read_required"

    changed = execute(tools, "edit_text", path="hit.txt", old_text="needle", new_text="changed")
    assert changed.status == "completed"
    assert (tmp_path / "hit.txt").read_text(encoding="utf-8") == "changed\nkeep\n"


def test_batch_continuation_without_body_does_not_authorize_edit(tmp_path):
    tools = FixtureTools(tmp_path)
    paths = [f"{index:02}.txt" for index in range(20)]
    original = "-" * 121 + "K" * 300 + "-" * 215 + "\na = True\n"
    for index, name in enumerate(paths):
        (tmp_path / name).write_text(original if index == 0 else "", encoding="utf-8")

    result = execute(tools, "find_in_files", paths=paths, text="K" * 300)
    assert "[more matches, continue with start_line=1]" in result.output
    assert "K" * 300 not in result.output

    rejected = execute(tools, "edit_text", path="00.txt", old_text="True", new_text="False")
    assert rejected.status == "failed"
    assert reason(rejected) == "read_required"
    assert (tmp_path / "00.txt").read_text(encoding="utf-8") == original
