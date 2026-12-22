"""F4：web_chat 执行器不再预截断输出，截断与落盘只由内核负责。

验收点：
1. 输出超过 120_000 字符时，执行器返回的是原始完整输出（不含中间截断标记）；
2. 内核 ``_bound_tool_output`` 落盘的 artifact 内容与原始完整输出 sha256 一致，
   中段内容可以从 artifact 里读回；
3. 送进上下文窗口的文本仍受工具规格的 max_output_chars 限制，失败标记不丢；
4. Hypothesis 随机长度属性：任何长度下截断只有一个主人，落盘即完整。
"""
from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from hypothesis import given, settings, strategies as st

from harness.tools.web_chat.tools import OUTPUT_LIMIT, WebToolExecutor
from oi_core.contracts import ToolCall, ToolResult
from oi_core.engine.tools import ToolExecutionMixin
from oi_core.tools import TOOL_SPECS

BASH_LIMIT = TOOL_SPECS["bash"].max_output_chars


class _KernelHost(ToolExecutionMixin):
    """最小内核宿主：只提供 ``_bound_tool_output`` 真正读取的字段。"""

    def __init__(self, workspace: Path) -> None:
        self.tool_specs = dict(TOOL_SPECS)
        self.workspace = str(workspace)
        self._sequence = 1


def _run_bash(executor: WebToolExecutor, raw: bytes, *, code: int = 0,
              timed_out: bool = False, cancelled: bool = False) -> ToolResult:
    call = ToolCall("call-1", "bash", {"command": "cat build.log"})
    with patch("harness.tools.web_chat.tools._run_process",
               return_value=(raw, b"", code, timed_out, cancelled)):
        return executor.execute(call)


def _bound(workspace: Path, call: ToolCall, result: ToolResult) -> ToolResult:
    return _KernelHost(workspace)._bound_tool_output(call, result)


def test_long_bash_output_is_not_pre_truncated_and_spills_complete(tmp_path, monkeypatch):
    monkeypatch.delenv("OI_RUN_DEADLINE_EPOCH", raising=False)
    # 超过 120k 的多段文本：头、中、尾都带唯一标记，便于验证中段没有丢。
    head = "HEAD-MARKER\n"
    middle = "\nMID-MARKER-" + ("m" * 97) + "-MID-MARKER\n"
    tail = "\nTAIL-MARKER\n"
    filler = ("A" * 99 + "\n")
    raw_text = head + filler * 1500 + middle + filler * 150 + tail
    assert len(raw_text) > OUTPUT_LIMIT

    executor = WebToolExecutor(tmp_path)
    call = ToolCall("call-1", "bash", {"command": "cat build.log"})
    result = _run_bash(executor, raw_text.encode("utf-8"))

    # 执行器交出的必须是原始完整输出，不能再夹一层中间截断。
    assert result.status == "completed"
    assert result.output == raw_text
    assert "chars in the middle" not in result.output

    bounded = _bound(tmp_path, call, result)

    assert bounded.status == "completed"
    assert bounded.artifact_uri
    assert len(bounded.output) <= BASH_LIMIT
    assert bounded.output.startswith("[full output: ")
    artifact = Path(bounded.artifact_uri)
    artifact_bytes = artifact.read_bytes()
    assert hashlib.sha256(artifact_bytes).hexdigest() == hashlib.sha256(
        raw_text.encode("utf-8")).hexdigest()
    assert artifact.read_text(encoding="utf-8") == raw_text
    # 中段能读回：偏移切片命中原始标记。
    offset = raw_text.index("MID-MARKER")
    assert raw_text[offset:offset + len("MID-MARKER")] == artifact.read_text(
        encoding="utf-8")[offset:offset + len("MID-MARKER")]
    # 预览里给出 artifact 路径和完整长度，模型可据此回读中段。
    assert str(artifact) in bounded.output
    assert f"{len(raw_text)} chars" in bounded.output


def test_failure_markers_survive_without_executor_clipping(tmp_path, monkeypatch):
    monkeypatch.delenv("OI_RUN_DEADLINE_EPOCH", raising=False)
    raw_text = "E" * (OUTPUT_LIMIT + 10_000)

    executor = WebToolExecutor(tmp_path)
    call = ToolCall("call-2", "bash", {"command": "make"})
    failed = _run_bash(executor, raw_text.encode("utf-8"), code=2)
    assert failed.status == "failed"
    assert failed.output == raw_text + "\n[exit 2]"

    bounded = _bound(tmp_path, call, failed)
    assert bounded.status == "failed"
    assert len(bounded.output) <= BASH_LIMIT
    # 状态标记必须留在预览尾部，否则失败会被当成成功。
    assert bounded.output.rstrip().endswith("[exit 2]")
    assert Path(bounded.artifact_uri).read_text(encoding="utf-8") == failed.output

    timed = _run_bash(executor, b"partial", timed_out=True)
    cancelled = _run_bash(executor, b"partial", cancelled=True)
    assert timed.output == "partial\n[TIMEOUT 300s]"
    assert cancelled.output == "partial\n[CANCELLED]"


@given(length=st.integers(min_value=0, max_value=200_000),
       suffix=st.text(alphabet="abXY0123-_\n", min_size=0, max_size=8))
@settings(max_examples=25, deadline=None)
def test_output_bound_is_the_only_owner_for_any_length(length, suffix):
    with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {"OI_RUN_DEADLINE_EPOCH": ""}, clear=False):
        raw_text = (("ab" * ((length // 2) + 1))[:length]) + suffix
        executor = WebToolExecutor(Path(directory))
        call = ToolCall("call-3", "bash", {"command": "echo"})
        result = _run_bash(executor, raw_text.encode("utf-8"))

        assert result.output == raw_text
        assert "chars in the middle" not in result.output

        bounded = _bound(Path(directory), call, result)
        if len(raw_text) <= BASH_LIMIT:
            assert bounded is result
            assert bounded.artifact_uri == ""
            assert bounded.output == raw_text
            return
        assert len(bounded.output) <= BASH_LIMIT
        assert bounded.output.startswith("[full output: ")
        artifact_bytes = Path(bounded.artifact_uri).read_bytes()
        assert hashlib.sha256(artifact_bytes).hexdigest() == hashlib.sha256(
            raw_text.encode("utf-8")).hexdigest()
        assert os.path.isfile(bounded.artifact_uri)