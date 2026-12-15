"""最小示例 adapter：契约与端到端回显。"""
from __future__ import annotations

from harness.examples.minimal_adapter import EchoAdapter, run_echo
from oi_core import AdapterProtocol, validate_adapter


def test_example_adapter_satisfies_contract():
    adapter = EchoAdapter("hi")
    assert validate_adapter(adapter) == []
    assert isinstance(adapter, AdapterProtocol)


def test_example_adapter_runs_end_to_end():
    assert run_echo("hello sdk") == "echo: hello sdk"


def test_example_adapter_handle_result_stops():
    adapter = EchoAdapter("hi")
    result = adapter.build_runtime().run()
    decision = adapter.handle_result(result)
    assert decision.stop is True
