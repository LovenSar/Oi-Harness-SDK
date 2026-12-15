"""D4 I5a：网络副作用原语只认 target_id，任意 host 串与非法形状必须拒绝。"""
from __future__ import annotations

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from adapters.awd import (
    AwdError, AwdPrimitives, InvalidTarget, Target, TargetRegistry, UnknownTargetId,
    normalize_target_id,
)


def _registry() -> TargetRegistry:
    return TargetRegistry([
        Target(id="box-1", host="10.0.0.1", port=8080),
        Target(id="box-2", host="10.0.0.2", port=80),
    ])


def _record_calls() -> tuple[list[tuple], object]:
    calls: list[tuple] = []

    def transport(url, method, headers, body):
        calls.append((url, method, dict(headers), body))
        return 200, b"ok"

    return calls, transport


# --- 注册表 -------------------------------------------------------------


def test_registry_resolves_registered_ids_only():
    registry = _registry()
    assert registry.resolve("BOX-1").host == "10.0.0.1"
    assert "box-2" in registry
    with pytest.raises(UnknownTargetId):
        registry.resolve("box-3")


def test_duplicate_ids_are_rejected():
    registry = _registry()
    with pytest.raises(InvalidTarget):
        registry.register(Target(id="box-1", host="10.9.9.9"))


def test_target_ids_that_look_like_urls_or_paths_are_rejected():
    for bad in ("http://evil.example.com", "1.2.3.4:80", "../../etc/passwd",
                "box 1", "", "box/1", "box?x=1"):
        with pytest.raises(InvalidTarget):
            normalize_target_id(bad)


# --- 原语签名 -----------------------------------------------------------


def test_http_request_builds_url_from_the_registry_not_from_arguments():
    calls, transport = _record_calls()
    primitives = AwdPrimitives(registry=_registry(), transport=transport)
    status, body = primitives.http_request("box-1", "get", "/api/health")
    assert (status, body) == (200, b"ok")
    assert calls[0][0] == "http://10.0.0.1:8080/api/health"
    assert calls[0][1] == "GET"


def test_http_request_rejects_absolute_urls_in_the_path():
    calls, transport = _record_calls()
    primitives = AwdPrimitives(registry=_registry(), transport=transport)
    for bad in ("http://evil.com/x", "//evil.com/x", "/x y", "x", "/a\\b"):
        with pytest.raises(InvalidTarget):
            primitives.http_request("box-1", "GET", bad)
    assert calls == []


def test_http_request_rejects_unknown_methods():
    primitives = AwdPrimitives(registry=_registry(), transport=_record_calls()[1])
    with pytest.raises(InvalidTarget):
        primitives.http_request("box-1", "TRACE", "/x")


def test_remote_exec_requires_an_argument_list_not_a_shell_string():
    seen = []
    primitives = AwdPrimitives(registry=_registry(), transport=_record_calls()[1],
                               executor=lambda target, argv: seen.append((target.id, list(argv)))
                               or {"ok": True})
    assert primitives.remote_exec("box-2", ["id"]) == {"ok": True}
    assert seen == [("box-2", ["id"])]
    with pytest.raises(InvalidTarget):
        primitives.remote_exec("box-2", "id; rm -rf /")


def test_remote_exec_without_an_executor_is_a_clear_refusal():
    primitives = AwdPrimitives(registry=_registry(), transport=_record_calls()[1])
    with pytest.raises(AwdError):
        primitives.remote_exec("box-1", ["id"])


def test_submit_flag_rejects_placeholders_and_resolves_target():
    seen = []
    primitives = AwdPrimitives(registry=_registry(), transport=_record_calls()[1],
                               submitter=lambda target, value: seen.append((target.id, value))
                               or {"status": "correct"})
    assert primitives.submit_flag("box-1", "flag{real_value}") == {"status": "correct"}
    assert seen == [("box-1", "flag{real_value}")]
    for bad in ("", "flag", "placeholder", "todo"):
        with pytest.raises(InvalidTarget):
            primitives.submit_flag("box-1", bad)


# --- A1：Hypothesis 属性测试，反例必须为 0 -----------------------------


@given(st.text(min_size=0, max_size=300))
@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
def test_a1_any_string_outside_the_registry_never_resolves(raw):
    registry = _registry()
    hosts = registry.hosts()
    try:
        target = registry.resolve(raw)
    except AwdError:
        return
    assert target.host in hosts
    assert target.id in registry.ids()


@given(st.sampled_from(["http://evil.example.com", "1.2.3.4:80", "evil.example.com",
                        "//evil.example.com/x", "10.0.0.1", "127.0.0.1", "box-1 ",
                        "BOX-1", "box-1\n", "box-1\x00"]))
@settings(max_examples=40, deadline=None)
def test_a1_host_like_strings_cannot_impersonate_a_registered_id(raw):
    registry = _registry()
    normalized = raw.strip().lower()
    if normalized == "box-1":
        assert registry.resolve(raw).id == "box-1"
        return
    with pytest.raises(AwdError):
        registry.resolve(raw)


@given(st.text(min_size=0, max_size=200))
@settings(max_examples=150, deadline=None)
def test_a1_arbitrary_paths_either_start_with_slash_or_are_rejected(path_text):
    calls, transport = _record_calls()
    primitives = AwdPrimitives(registry=_registry(), transport=transport)
    try:
        primitives.http_request("box-1", "GET", path_text)
    except InvalidTarget:
        assert calls == []
        return
    url, method, _, _ = calls[0]
    assert url.startswith("http://10.0.0.1:8080/")
    assert "://" not in url[7:]


@given(st.text(min_size=1, max_size=40))
@settings(max_examples=80, deadline=None)
def test_a1_argv_strings_are_never_accepted(item):
    primitives = AwdPrimitives(registry=_registry(), transport=_record_calls()[1],
                               executor=lambda target, argv: True)
    try:
        primitives.remote_exec("box-1", [item])
    except InvalidTarget:
        return
    assert "\x00" not in item and len(item) <= 256
