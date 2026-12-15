"""security.py 的单元测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from knowledge_engine.security import (
    SecurityFinding,
    contains_private_key,
    is_blocked_path,
    redact,
    scan,
    scan_file,
)

FLAG = "FLAG{deadbeefcafe1234}"
JWT = (
    "eyJhbGciOiJIUzI1NiJ9."
    "eyJzdWIiOiIxMjM0NTY3ODkwIn0."
    "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
)
BEARER = "Bearer abcdefghijklmnopqrstuvwxyz012345"
AWS_KEY = "AKIAIOSFODNN7EXAMPLE"
USERINFO = "https://alice:s3cr3t@internal.example.com/path"
PRIVATE_KEY = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA...\n-----END RSA PRIVATE KEY-----"


def kinds(text: str) -> list[str]:
    return [finding.kind for finding in scan(text)]


def test_flag_detected_case_insensitive() -> None:
    assert kinds(f"leak {FLAG} here") == ["flag"]
    assert kinds("ctf{abcd}") == ["flag"]
    assert scan("FLAG{abc}") == []  # 内容不足 4 字符


def test_placeholder_flag_detected() -> None:
    assert kinds("use FLAG{...} here") == ["flag_placeholder"]
    assert kinds("grep -o 'FLAG{[^}]*}'") == ["flag_placeholder"]
    assert scan("FLAG{abc}") == []


def test_truncated_flag_detected() -> None:
    # 实战笔记里的 flag 常被截断，没有闭合括号也必须命中。
    assert kinds("flag 已拿到: FLAG{57750525d70be3defac…") == ["flag"]
    redacted, _ = redact("FLAG{57750525d70be3defac…")
    assert "57750525" not in redacted


def test_jwt_detected() -> None:
    assert kinds(f"token={JWT}") == ["jwt"]


def test_bearer_detected() -> None:
    assert kinds(f"Authorization: {BEARER}") == ["bearer"]


def test_bearer_too_short_not_detected() -> None:
    assert scan("Bearer short") == []


def test_private_key_detected() -> None:
    findings = scan(PRIVATE_KEY)
    assert [f.kind for f in findings] == ["private_key"]
    assert contains_private_key(PRIVATE_KEY)
    assert not contains_private_key("-----BEGIN CERTIFICATE-----")


def test_aws_access_key_detected() -> None:
    assert kinds(f"key {AWS_KEY}") == ["aws_access_key"]


def test_url_userinfo_detected() -> None:
    assert kinds(USERINFO) == ["url_userinfo"]
    assert scan("https://example.com/path") == []


def test_scan_returns_offsets_and_preview() -> None:
    text = f"prefix {FLAG} suffix"
    (finding,) = scan(text)
    assert isinstance(finding, SecurityFinding)
    assert text[finding.start : finding.end] == FLAG
    assert FLAG not in finding.preview
    assert finding.preview.startswith("FLAG{")


def test_scan_multiple_findings_sorted_and_non_overlapping() -> None:
    text = f"{AWS_KEY} then {FLAG} then {JWT}"
    findings = scan(text)
    assert [f.kind for f in findings] == ["aws_access_key", "flag", "jwt"]
    assert all(a.end <= b.start for a, b in zip(findings, findings[1:]))


def test_redact_replaces_all_and_keeps_surroundings() -> None:
    text = f"a {FLAG} b {JWT} c {AWS_KEY} d"
    redacted, findings = redact(text)
    assert len(findings) == 3
    assert redacted == (
        "a [REDACTED:flag] b [REDACTED:jwt] c [REDACTED:aws_access_key] d"
    )
    for secret in (FLAG, JWT, AWS_KEY):
        assert secret not in redacted


def test_redact_no_findings_returns_same_text() -> None:
    text = "nothing sensitive here"
    assert redact(text) == (text, [])


def test_redact_private_key_still_replaces() -> None:
    redacted, findings = redact(PRIVATE_KEY)
    assert redacted.startswith("[REDACTED:private_key]")
    assert "BEGIN RSA PRIVATE KEY" not in redacted
    assert [f.kind for f in findings] == ["private_key"]


def test_redact_userinfo_and_bearer() -> None:
    redacted, _ = redact(f"{USERINFO} {BEARER}")
    assert redacted.startswith("[REDACTED:url_userinfo]")
    assert "[REDACTED:bearer]" in redacted
    assert "s3cr3t" not in redacted


def test_redact_empty_text() -> None:
    assert redact("") == ("", [])


def test_scan_file(tmp_path: Path) -> None:
    path = tmp_path / "note.md"
    path.write_text(f"hello {FLAG}", encoding="utf-8")
    assert [f.kind for f in scan_file(path)] == ["flag"]


def test_scan_file_missing_or_binary(tmp_path: Path) -> None:
    assert scan_file(tmp_path / "missing.md") == []
    binary = tmp_path / "blob.bin"
    binary.write_bytes(b"\xff\xfe\x00\x00")
    assert scan_file(binary) == []


@pytest.mark.parametrize(
    "path",
    [
        Path(".git/config"),
        Path("repo/runs-native/x.json"),
        Path("x/logs/run.log"),
        Path("x/data/raw.json"),
        Path("pkg/__pycache__/m.pyc"),
        Path(".venv/lib/python.py"),
        Path(".venv-rag/state.json"),
        Path("certs/server.pem"),
        Path("certs/server.KEY"),
        Path("certs/bundle.p12"),
        Path("certs/bundle.pfx"),
    ],
)
def test_is_blocked_path_true(path: Path) -> None:
    assert is_blocked_path(path)


@pytest.mark.parametrize(
    "path",
    [
        Path("knowledge/records/a.json"),
        Path("knowledge/skills/x/SKILL.md"),
        Path("PLAYBOOK.md"),
        Path("logs.md"),
    ],
)
def test_is_blocked_path_false(path: Path) -> None:
    assert not is_blocked_path(path)
