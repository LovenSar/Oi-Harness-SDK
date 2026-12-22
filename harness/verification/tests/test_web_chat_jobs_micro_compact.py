"""F6：后台 job 终态结果不可被 micro-compact 折叠清空。

内核消费链路（只读调研结论）：

- ``oi_core.tools.ToolSpec.micro_compactable`` 声明某工具结果是否属于可回捞的
  批量数据；``oi_core.tools.micro_compactable_tool_names`` 按规格表推导可折叠
  工具名。
- ``oi_core.context._core`` 在 ``_collect_compactable`` 里按这个门槛筛选旧轮次
  结果，``_clear_openai_results`` / ``_clear_embedded_results`` 把命中的旧结果
  清空（短结果直接清除，长结果只留头部摘录）。
- 终态（exited/timeout/stopped）job 的 rc 与状态文本是后续决策依据，丢掉结果
  就丢掉了状态，因此 ``JOB_TOOL_SPEC`` 必须整体标记为不可微压缩。

本文件覆盖：

1. 规格声明：``job`` 不在由规格表推导的可折叠集合内；
2. 内嵌块形态（``[tool_result ... name=job ...]``）：旧 read_file 结果被清空，
   job 终态结果的 rc 与关键文本逐字保留；
3. OpenAI 工具消息形态（``role="tool"`` 且带 ``name=job``）：同上；
4. 真实 ``ShellJobManager`` 产出的终态结果（exited/stopped/timeout）进入压缩
   序列后，rc 与状态标记逐字可取出；
5. Hypothesis 属性用例：任意终态、rc 与标记文本，两轮微压缩后不丢失。
"""
from __future__ import annotations

import time
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import given, settings, strategies as st

from oi_core.contracts import ToolCall
from oi_core.context import MICRO_COMPACT_CLEARED, micro_compact_messages
from oi_core.tools import micro_compactable_tool_names

from harness.tools.web_chat.jobs import JOB_TOOL_SPEC, ShellJobManager
from harness.tools.web_chat.tools import _bash_executable

NO_BASH = _bash_executable() is None


# ---- 消息构造 ---------------------------------------------------------------


def _embedded_block(call_id: str, name: str, body: str,
                    status: str = "completed") -> str:
    return f"[tool_result call_id={call_id} name={name} status={status}]\n{body}"


def _read_file_block(call_id: str, filler: str) -> str:
    return _embedded_block(call_id, "read_file", filler * 500)


def _openai_tool_message(call_id: str, name: str, body: str) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "name": name,
            "content": body}


def _embedded_compact_messages(job_body: str) -> list[dict]:
    # c1 与 c2 用不同填充，便于区分"最旧的被清空、最近的保留"。
    rf1, rf2, job_block = (_read_file_block("c1", "x"),
                          _read_file_block("c2", "y"),
                          _embedded_block("c3", "job", job_body))
    return [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "Result:\n" + rf1 + "\n\n" + rf2
         + "\n\n" + job_block},
    ]


def _openai_compact_messages(job_body: str) -> list[dict]:
    return [
        _openai_tool_message("c1", "read_file", "x" * 400),
        _openai_tool_message("c2", "read_file", "y" * 400),
        _openai_tool_message("c3", "job", job_body),
    ]


# ---- 规格声明 ---------------------------------------------------------------


def test_job_spec_is_not_micro_compactable():
    assert JOB_TOOL_SPEC.name == "job"
    assert JOB_TOOL_SPEC.micro_compactable is False
    # 按规格表推导可折叠集合：即使把 job 放进运行时规格表，也必须被排除。
    compactable = micro_compactable_tool_names({"job": JOB_TOOL_SPEC})
    assert "job" not in compactable


# ---- 内嵌块形态 -------------------------------------------------------------


def test_terminal_job_result_survives_embedded_micro_compact():
    job_body = (
        "job ab12cd34 exited rc=3 elapsed=1s\n"
        "[log tail: ...]\n"
        "before\n"
        "JOB_MARKER_9f2e"
    )
    messages = _embedded_compact_messages(job_body)
    result, changed, _ = micro_compact_messages(messages, keep_recent=1)

    assert changed is True
    content = result[1]["content"]
    # 对照：最旧的 read_file 结果被清空（c1 的 x 填充消失），最近的保留项
    # （c2 的 y 填充）不动，证明压缩确实跑过而非整条消息原样返回。
    assert MICRO_COMPACT_CLEARED in content
    assert "x" * 500 not in content
    assert "y" * 500 in content
    # job 终态结果整体原样保留：rc 行、日志标记、关键文本逐字可取出。
    for line in job_body.splitlines():
        assert line in content


def test_terminal_job_result_survives_openai_tool_message_micro_compact():
    job_body = (
        "job ab12cd34 exited rc=3 elapsed=1s\n"
        "[log tail: ...]\n"
        "before\n"
        "JOB_MARKER_9f2e"
    )
    messages = _openai_compact_messages(job_body)
    result, changed, _ = micro_compact_messages(messages, keep_recent=1)

    assert changed is True
    # 对照：最旧的 read_file 结果被清空；最近的 read_file 作为保留项不动。
    assert result[0]["content"].startswith(MICRO_COMPACT_CLEARED)
    # job 消息原样保留。
    assert result[2]["content"] == job_body


def test_job_result_survives_repeated_micro_compact():
    job_body = "job ab12cd34 exited rc=7 elapsed=2s\nJOB_MARKER_55aa"
    messages = _openai_compact_messages(job_body)
    first, _, _ = micro_compact_messages(messages, keep_recent=1)
    second, _, _ = micro_compact_messages(first, keep_recent=1)

    assert "exited rc=7" in second[2]["content"]
    assert "JOB_MARKER_55aa" in second[2]["content"]


# ---- 真实 ShellJobManager 终态结果 ------------------------------------------


def _make_call(action: str, **args) -> ToolCall:
    return ToolCall(id=f"c-{action}", name="job",
                    arguments={"action": action, **args})


def _run_start(manager: ShellJobManager, command: str) -> str:
    started = manager.handle(
        _make_call("start", command=command), _make_call("start", command=command).arguments)
    assert started.status == "completed", started.error
    return started.output.split()[1]


def _wait(manager: ShellJobManager, job_id: str, seconds: int = 15):
    return manager.handle(
        _make_call("status", job_id=job_id, wait_seconds=seconds),
        _make_call("status", job_id=job_id, wait_seconds=seconds).arguments)


def _assert_job_body_survives_compact(job_output: str, expected: tuple[str, ...]):
    for messages in (_embedded_compact_messages(job_output),
                     _openai_compact_messages(job_output)):
        result, changed, _ = micro_compact_messages(messages, keep_recent=1)
        body = (result[1]["content"] if messages[0]["role"] != "tool"
                else result[2]["content"])
        for token in expected:
            assert token in body


@pytest.mark.skipif(NO_BASH, reason="bash is unavailable")
def test_real_exited_job_result_survives_compact():
    with TemporaryDirectory() as directory:
        manager = ShellJobManager(Path(directory), max_seconds=60)
        try:
            job_id = _run_start(manager, "echo before; exit 3")
            result = _wait(manager, job_id)
            assert result.status == "completed"
            assert "exited rc=3" in result.output
            assert "before" in result.output
            _assert_job_body_survives_compact(result.output,
                                               ("exited rc=3", "before"))
        finally:
            manager.cancel_all()


@pytest.mark.skipif(NO_BASH, reason="bash is unavailable")
def test_real_stopped_job_result_survives_compact():
    with TemporaryDirectory() as directory:
        manager = ShellJobManager(Path(directory), max_seconds=60)
        try:
            job_id = _run_start(manager, "sleep 30")
            stopped = manager.handle(
                _make_call("stop", job_id=job_id),
                _make_call("stop", job_id=job_id).arguments)
            assert "stopped" in stopped.output
            _assert_job_body_survives_compact(stopped.output, ("stopped",))
        finally:
            manager.cancel_all()


@pytest.mark.skipif(NO_BASH, reason="bash is unavailable")
def test_real_timeout_job_result_survives_compact():
    with TemporaryDirectory() as directory:
        manager = ShellJobManager(Path(directory), max_seconds=60)
        try:
            job_id = _run_start(manager, "sleep 30")
            job = manager._jobs[job_id]
            job.deadline = time.monotonic() - 1
            result = _wait(manager, job_id, seconds=5)
            assert "timeout" in result.output
            _assert_job_body_survives_compact(result.output, ("timeout",))
        finally:
            manager.cancel_all()


# ---- Hypothesis 属性用例 ----------------------------------------------------


@given(state=st.sampled_from(("exited", "timeout", "stopped")),
       rc=st.integers(min_value=0, max_value=127),
       marker=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-_",
                      min_size=4, max_size=12))
@settings(max_examples=25, deadline=None)
def test_terminal_head_and_marker_survive_compact(state, rc, marker):
    # 与 ``ShellJobManager._render`` 一致：rc 仅在非 None 时进头部。
    rc_text = f" rc={rc}" if state == "exited" else ""
    head = f"job ab12cd34 {state}{rc_text} elapsed=1s"
    job_body = f"{head}\n{marker}"

    embedded = _embedded_compact_messages(job_body)
    embedded_result, _, _ = micro_compact_messages(embedded, keep_recent=1)
    assert head in embedded_result[1]["content"]
    assert marker in embedded_result[1]["content"]

    openai = _openai_compact_messages(job_body)
    openai_result, _, _ = micro_compact_messages(openai, keep_recent=1)
    assert head in openai_result[2]["content"]
    assert marker in openai_result[2]["content"]


if __name__ == "__main__":
    pytest.main([__file__, "-q"])
