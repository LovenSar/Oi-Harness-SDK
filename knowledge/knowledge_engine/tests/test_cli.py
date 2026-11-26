"""cli.py 的构建、检索、读取、覆盖度与审计测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from knowledge_engine.cli import main


@pytest.fixture
def index_path(sample_root: Path, tmp_path: Path) -> Path:
    target = tmp_path / "index" / "knowledge.sqlite3"
    assert main(["build", "--root", str(sample_root), "--index", str(target)]) == 0
    return target


def test_build_writes_index_and_build_json(
    sample_root: Path, index_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    info_path = index_path.parent / "build.json"
    assert index_path.exists()
    assert info_path.exists()

    info = json.loads(info_path.read_text(encoding="utf-8"))
    assert info["nodes"] == 7
    assert info["edges"] == 4
    assert info["skipped"] == 1
    assert info["redactions"] == 3
    assert info["blocked"] == 1
    assert info["taxonomy_version"] == {}
    assert info["build_id"]
    assert info["built_at"]


def test_build_json_flag(
    sample_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "index" / "knowledge.sqlite3"
    assert main(["build", "--root", str(sample_root), "--index", str(target), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["nodes"] == 7
    assert payload["edges"] == 4


def test_build_no_adapters(
    sample_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "index" / "knowledge.sqlite3"
    assert (
        main(
            [
                "build",
                "--root",
                str(sample_root),
                "--index",
                str(target),
                "--no-adapters",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["nodes"] == 3
    assert payload["edges"] == 3

    # 适配器节点不存在，read 应返回非零。
    assert main(["read", "K-RECIPE-skill-demo-skill", "--index", str(target)]) == 1


def test_search_json(index_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["search", "Demo", "--index", str(index_path), "--json"]) == 0
    results = json.loads(capsys.readouterr().out)
    assert isinstance(results, list)
    ids = {item["id"] for item in results}
    assert "K-RECIPE-skill-demo-skill" in ids
    item = next(item for item in results if item["id"] == "K-RECIPE-skill-demo-skill")
    assert item["type"] == "recipe"
    assert "demo-skill" in item["tags"]


def test_search_filters(index_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        main(
            [
                "search",
                "CWE",
                "--index",
                str(index_path),
                "--type",
                "recipe",
                "--tag",
                "demo-skill",
                "--limit",
                "5",
                "--json",
            ]
        )
        == 0
    )
    results = json.loads(capsys.readouterr().out)
    assert results
    assert all(item["type"] == "recipe" for item in results)


def test_search_human_output(index_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["search", "Demo", "--index", str(index_path)]) == 0
    output = capsys.readouterr().out
    assert "K-RECIPE-skill-demo-skill" in output
    assert "\n" in output


def test_search_no_results(index_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["search", "zzzz-no-such-term", "--index", str(index_path)]) == 0
    assert "没有匹配结果" in capsys.readouterr().out


def test_read_node(index_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["read", "K-RECIPE-skill-demo-skill", "--index", str(index_path)]) == 0
    output = capsys.readouterr().out
    assert "K-RECIPE-skill-demo-skill" in output
    assert "[REDACTED:flag]" in output
    assert "FLAG{fixtureflag1234}" not in output


def test_read_max_chars(index_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        main(
            [
                "read",
                "K-LESSON-playbook",
                "--index",
                str(index_path),
                "--max-chars",
                "20",
            ]
        )
        == 0
    )
    assert len(capsys.readouterr().out) <= 21  # 含换行


def test_read_missing(index_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["read", "K-RECIPE-missing", "--index", str(index_path)]) == 1
    captured = capsys.readouterr()
    assert "未找到节点" in captured.err


def test_coverage_json(index_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        main(["coverage", "--axis", "type", "--index", str(index_path), "--json"]) == 0
    )
    counts = json.loads(capsys.readouterr().out)
    assert counts == {"lesson": 1, "recipe": 5, "technique": 1}


def test_coverage_human(index_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["coverage", "--axis", "type", "--index", str(index_path)]) == 0
    output = capsys.readouterr().out
    assert "recipe\t5" in output


def test_coverage_taxonomy_axes(
    index_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["coverage", "--axis", "attack", "--index", str(index_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"T1190": 1}

    assert main(["coverage", "--axis", "cwe", "--index", str(index_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"CWE-89": 2, "CWE-79": 1}


def test_search_by_cwe(index_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert (
        main(["search", "CWE", "--cwe", "CWE-79", "--index", str(index_path), "--json"]) == 0
    )
    results = json.loads(capsys.readouterr().out)
    assert [item["id"] for item in results] == ["K-RECIPE-skill-demo-skill"]


def test_audit(sample_root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["audit", "--root", str(sample_root)]) == 0
    output = capsys.readouterr().out
    assert "敏感命中" in output
    assert "禁止/私钥文件" in output


def test_audit_json(sample_root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["audit", "--root", str(sample_root), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["files"] > 0
    assert "sensitive" in payload
    assert any(hit["kind"] == "private_key" for hit in payload["sensitive"])


def test_missing_index_reports_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "nope" / "knowledge.sqlite3"
    assert main(["search", "x", "--index", str(missing)]) == 1
    captured = capsys.readouterr()
    assert "错误" in captured.err
    assert "Traceback" not in captured.err


def test_missing_root_reports_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["build", "--root", str(tmp_path / "absent")]) == 1
    captured = capsys.readouterr()
    assert "错误" in captured.err
    assert "Traceback" not in captured.err


def test_build_failure_returns_nonzero(
    sample_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "index-dir"
    target.mkdir()
    assert main(["build", "--root", str(sample_root), "--index", str(target)]) == 1
    assert "错误" in capsys.readouterr().err
