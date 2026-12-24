"""Platform settings the console writes before the router may start."""
from __future__ import annotations

from contextlib import contextmanager
import os
import sys
import types
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "harness" / "tools"))

import local_chat_platform as platform  # noqa: E402

PLATFORM_KEYS = ("CTFY_PLATFORM_URL", "CTFY_BASE_URL", "CTFY_TOKEN",
                 "CTFY_COMPETITION_ID", "BENCHMARK_BASE_URL", "BENCHMARK_TOKEN")


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch, tmp_path):
    """Keep the real .env and the real environment out of every test."""
    for key in PLATFORM_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(platform, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(platform, "_HEALTH_CACHE", {"at": 0.0, "value": {}})
    return tmp_path


def test_status_names_the_missing_settings():
    status = platform.platform_status()
    assert status["configured"] is False
    assert status["missing"] == ["CTFY_PLATFORM_URL", "CTFY_TOKEN",
                                 "CTFY_COMPETITION_ID"]


def test_status_is_configured_once_every_setting_is_present(monkeypatch):
    monkeypatch.setenv("CTFY_PLATFORM_URL", "https://ctfy.example")
    monkeypatch.setenv("CTFY_TOKEN", "token")
    monkeypatch.setenv("CTFY_COMPETITION_ID", "comp-1")
    status = platform.platform_status()
    assert status["configured"] is True
    assert status["missing"] == []
    assert status["base_url"] == "https://ctfy.example"
    assert status["competition_id"] == "comp-1"


def test_status_accepts_the_ctfy_base_url_alias(monkeypatch):
    monkeypatch.setenv("CTFY_BASE_URL", "https://alias.example")
    monkeypatch.setenv("CTFY_TOKEN", "token")
    monkeypatch.setenv("CTFY_COMPETITION_ID", "comp-1")
    status = platform.platform_status()
    assert status["configured"] is True
    assert status["style"] == "ctfy"
    assert status["base_url"] == "https://alias.example"


def test_status_prefers_complete_legacy_settings_like_router_launch(monkeypatch):
    monkeypatch.setenv("CTFY_PLATFORM_URL", "https://ctfy.example")
    monkeypatch.setenv("CTFY_TOKEN", "ctfy-token")
    monkeypatch.setenv("CTFY_COMPETITION_ID", "comp-1")
    monkeypatch.setenv("BENCHMARK_BASE_URL", "https://legacy.example")
    monkeypatch.setenv("BENCHMARK_TOKEN", "legacy-token")
    status = platform.platform_status()
    assert status["style"] == "legacy"
    assert status["base_url"] == "https://legacy.example"


def test_save_settings_writes_the_env_file_and_applies_it(tmp_path):
    result = platform.save_settings({
        "token": "secret-token",
        "competition_id": "comp-1",
        "platform_url": "https://ctfy.example",
    })
    assert result["ok"] is True
    assert os.environ["CTFY_TOKEN"] == "secret-token"
    assert os.environ["CTFY_COMPETITION_ID"] == "comp-1"
    text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "CTFY_TOKEN=secret-token" in text
    assert "CTFY_COMPETITION_ID=comp-1" in text
    assert "CTFY_PLATFORM_URL=https://ctfy.example" in text
    if os.name != "nt":
        # Windows 的 chmod 只切换只读位，POSIX 权限位断言仅适用于类 Unix。
        assert oct((tmp_path / ".env").stat().st_mode)[-3:] == "600"


def test_save_settings_keeps_the_other_lines(tmp_path):
    (tmp_path / ".env").write_text(
        "LLM_MODEL=kept\n# a comment\nCTFY_TOKEN=old\n", encoding="utf-8")
    platform.save_settings({"token": "new", "competition_id": "comp-1",
                            "platform_url": "https://ctfy.example"})
    text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "LLM_MODEL=kept" in text
    assert "# a comment" in text
    assert "CTFY_TOKEN=new" in text
    assert "CTFY_TOKEN=old" not in text


def test_save_settings_rejects_an_incomplete_form():
    with pytest.raises(ValueError):
        platform.save_settings({"token": "", "competition_id": "c",
                                "platform_url": "https://ctfy.example"})
    with pytest.raises(ValueError):
        platform.save_settings({"token": "t", "competition_id": "",
                                "platform_url": "https://ctfy.example"})
    with pytest.raises(ValueError):
        platform.save_settings({"token": "t", "competition_id": "c",
                                "platform_url": "ctfy.example"})


def test_a_competition_link_yields_the_base_and_the_id():
    parsed = platform.parse_competition(
        "https://ctfy.io/competitions/c0d8b4e3dd3b42c095d63d7dfa66431f/team")
    assert parsed["platform_url"] == "https://ctfy.io"
    assert parsed["competition_id"] == "c0d8b4e3dd3b42c095d63d7dfa66431f"


def test_a_link_without_the_team_page_still_works():
    parsed = platform.parse_competition(
        "https://ctfy.tsinghua.edu.cn/competitions/comp-1")
    assert parsed["platform_url"] == "https://ctfy.tsinghua.edu.cn"
    assert parsed["competition_id"] == "comp-1"


def test_a_bare_id_stays_an_id():
    parsed = platform.parse_competition("c0d8b4e3dd3b42c095d63d7dfa66431f")
    assert parsed["competition_id"] == "c0d8b4e3dd3b42c095d63d7dfa66431f"
    assert parsed["platform_url"] == ""


def test_a_host_without_a_path_is_not_a_competition():
    parsed = platform.parse_competition("ctfy.io")
    assert parsed["platform_url"] == "https://ctfy.io"
    assert parsed["competition_id"] == ""


def test_save_settings_takes_a_competition_link(tmp_path):
    platform.save_settings({
        "token": "secret-token",
        "competition": "https://ctfy.io/competitions/comp-9/team",
    })
    text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "CTFY_PLATFORM_URL=https://ctfy.io" in text
    assert "CTFY_COMPETITION_ID=comp-9" in text
    assert os.environ["CTFY_COMPETITION_ID"] == "comp-9"


def test_save_settings_keeps_the_token_when_it_is_not_given(tmp_path, monkeypatch):
    monkeypatch.setenv("CTFY_TOKEN", "kept-token")
    platform.save_settings({"competition": "https://ctfy.io/competitions/comp-9"})
    assert os.environ["CTFY_TOKEN"] == "kept-token"
    text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "CTFY_TOKEN=kept-token" not in text


def test_read_env_masks_the_credentials(tmp_path):
    (tmp_path / ".env").write_text(
        "LLM_MODEL=kept\nCTFY_TOKEN=secret-token\n", encoding="utf-8")
    entries = {entry["key"]: entry for entry in platform.read_env()}
    assert entries["LLM_MODEL"]["value"] == "kept"
    assert entries["LLM_MODEL"]["secret"] is False
    assert entries["CTFY_TOKEN"]["value"] == ""
    assert entries["CTFY_TOKEN"]["secret"] is True
    assert entries["CTFY_TOKEN"]["set"] is True


def test_write_env_sets_and_removes(tmp_path):
    (tmp_path / ".env").write_text("OLD_KEY=old\n", encoding="utf-8")
    platform.write_env({"NEW_KEY": "new"}, ["OLD_KEY"])
    text = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "NEW_KEY=new" in text
    assert "OLD_KEY" not in text
    assert os.environ["NEW_KEY"] == "new"
    assert "OLD_KEY" not in os.environ


def test_write_env_rejects_an_invalid_name():
    with pytest.raises(ValueError):
        platform.write_env({"not a name": "x"}, [])


def test_configure_competition_restarts_the_router(monkeypatch):
    started = []
    monkeypatch.setattr(platform, "probe_token",
                        lambda base, token: {"ok": True, "reason": "令牌可用"})
    monkeypatch.setattr(platform, "restart_router",
                        lambda: started.append("restart")
                        or {"ok": True, "pid": 11})
    monkeypatch.setenv("CTFY_TOKEN", "kept-token")
    result = platform.configure_competition(
        "https://ctfy.io/competitions/comp-7/team")
    assert result["ok"] is True
    assert started == ["restart"]
    assert result["settings"]["CTFY_COMPETITION_ID"] == "comp-7"
    assert result["settings"]["CTFY_PLATFORM_URL"] == "https://ctfy.io"


def test_configure_competition_rejects_a_link_without_an_id():
    with pytest.raises(ValueError):
        platform.configure_competition("https://ctfy.io")


class _Response:
    def __init__(self, status: int):
        self.status_code = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _probe_stub(health: int | None, auth: int | None, error: str = ""):
    """Answer the public health call and the authenticated call separately."""

    @contextmanager
    def fake_stream(method, url, **_kwargs):
        if platform.HEALTH_PATH in url:
            if health is None:
                raise httpx.ConnectError(error or "no route to host")
            yield _Response(health)
            return
        if auth is None:
            raise httpx.ConnectError(error or "no route to host")
        yield _Response(auth)

    return fake_stream


def test_probe_reports_a_token_the_platform_rejected(monkeypatch):
    monkeypatch.setattr(platform, "stream_request",
                        _probe_stub(200, 403))
    result = platform.probe_token("https://ctfy.example", "secret-token")
    assert result["ok"] is False
    assert "吊销" in result["reason"]
    assert result["platform_ok"] is True


def test_probe_reports_a_missing_token(monkeypatch):
    monkeypatch.setattr(platform, "stream_request",
                        _probe_stub(200, 401))
    result = platform.probe_token("https://ctfy.example", "secret-token")
    assert result["ok"] is False
    assert "令牌无效" in result["reason"]


def test_probe_skips_a_platform_without_the_endpoint(monkeypatch):
    monkeypatch.setattr(platform, "stream_request",
                        _probe_stub(200, 404))
    result = platform.probe_token("https://legacy.example", "secret-token")
    assert result["ok"] is None


def test_probe_reports_an_unreachable_platform(monkeypatch):
    monkeypatch.setattr(platform, "stream_request",
                        _probe_stub(None, None))
    result = platform.probe_token("https://ctfy.example", "secret-token")
    assert result["ok"] is None
    assert result["platform_ok"] is False
    assert "无法连接平台" in result["platform_reason"]


def test_probe_does_not_block_a_platform_that_is_down(monkeypatch):
    # A platform that is unavailable answers 5xx to every request, so the
    # probe may only report it; it must not call the token invalid.
    monkeypatch.setattr(platform, "stream_request",
                        _probe_stub(503, 503))
    result = platform.probe_token("https://ctfy.example", "secret-token")
    assert result["ok"] is None
    assert result["platform_ok"] is False
    assert "暂时不可用" in result["reason"]


def test_probe_keeps_a_healthy_platform_distinct_from_an_unverified_token(
        monkeypatch):
    # The platform answers, but its authenticated endpoint is down: the
    # token is unverified, not invalid, and the platform is fine.
    monkeypatch.setattr(platform, "stream_request",
                        _probe_stub(200, 503))
    result = platform.probe_token("https://ctfy.example", "secret-token")
    assert result["ok"] is None
    assert result["platform_ok"] is True
    assert result["platform_reason"] == "平台可达"
    assert "令牌未校验" in result["reason"]


def test_platform_health_reports_a_reachable_platform(monkeypatch):
    monkeypatch.setenv("CTFY_PLATFORM_URL", "https://ctfy.example")
    monkeypatch.setattr(platform, "stream_request",
                        _probe_stub(200, 200))
    health = platform.platform_health()
    assert health["ok"] is True
    assert health["reason"] == "平台可达"


def test_platform_health_uses_the_selected_platform_base(monkeypatch):
    monkeypatch.setenv("CTFY_PLATFORM_URL", "https://ctfy.example")
    monkeypatch.setenv("CTFY_TOKEN", "ctfy-token")
    monkeypatch.setenv("CTFY_COMPETITION_ID", "comp-1")
    monkeypatch.setenv("BENCHMARK_BASE_URL", "https://legacy.example")
    monkeypatch.setenv("BENCHMARK_TOKEN", "legacy-token")
    seen = []

    @contextmanager
    def fake_stream(method, url, **_kwargs):
        seen.append(url)
        yield _Response(200)

    monkeypatch.setattr(platform, "stream_request", fake_stream)
    assert platform.platform_health()["ok"] is True
    assert seen == ["https://legacy.example/api/v1/competitions"]


def test_platform_health_reports_an_unreachable_platform(monkeypatch):
    monkeypatch.setenv("CTFY_PLATFORM_URL", "https://ctfy.example")
    monkeypatch.setattr(platform, "stream_request",
                        _probe_stub(None, None))
    health = platform.platform_health()
    assert health["ok"] is False
    assert "无法连接平台" in health["reason"]


def test_platform_health_needs_a_platform_address(monkeypatch):
    health = platform.platform_health()
    assert health["ok"] is False
    assert "未配置平台地址" in health["reason"]


def test_start_router_uses_the_router_launcher(monkeypatch):
    called = {}

    def fake_launch(seed_sessions=None, *, workers=0, active_slots=3,
                    work_root=None):
        called["workers"] = workers
        called["active_slots"] = active_slots
        return {"ok": True, "pid": 42}

    monkeypatch.setitem(sys.modules, "local_chat_router",
                        types.SimpleNamespace(launch=fake_launch))
    result = platform.start_router()
    assert result["ok"] is True
    assert called == {"workers": 0, "active_slots": 3}


def test_the_console_endpoint_saves_the_settings_and_starts_the_router(
        monkeypatch, tmp_path):
    import http.client
    import json
    import threading
    from http.server import ThreadingHTTPServer

    import local_chat_web

    monkeypatch.setattr(platform, "ENV_FILE", tmp_path / ".env")
    monkeypatch.setattr(platform, "probe_token",
                        lambda base, token: {"ok": True, "reason": "令牌可用"})
    started = []
    monkeypatch.setattr(platform, "start_router",
                        lambda: started.append("start") or {"ok": True, "pid": 7})
    server = ThreadingHTTPServer(("127.0.0.1", 0), local_chat_web.ChatHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection(
            "127.0.0.1", server.server_address[1], timeout=5)
        body = json.dumps({"token": "secret-token", "competition_id": "comp-1",
                           "platform_url": "https://ctfy.example"})
        connection.request("POST", "/api/router/platform", body=body,
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        payload = json.loads(response.read())
        assert response.status == 200
        assert payload["ok"] is True
        assert "secret-token" not in json.dumps(payload)
        assert started == ["start"]
        text = (tmp_path / ".env").read_text(encoding="utf-8")
        assert "CTFY_TOKEN=secret-token" in text
    finally:
        server.shutdown()
        server.server_close()
