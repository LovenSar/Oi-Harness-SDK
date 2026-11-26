from __future__ import annotations

from agent_runtime.contracts import ModelResponse, RunStatus
from agent_runtime.engine import AgentRuntime, RuntimeHooks
from agent_runtime.policy import AllowAllPolicy


class CacheModel:
    def __init__(self, metrics):
        self.metrics = metrics

    def complete(self, messages):
        return ModelResponse(
            text="done",
            history_items=({"role": "assistant", "content": "done"},),
            input_tokens=100,
            output_tokens=10,
            metrics=self.metrics,
        )

    @staticmethod
    def format_tool_results(results):
        return ({"role": "user", "content": "ok"},)


class NoopTools:
    def execute(self, call):
        return "ok"


def _summary(metrics):
    events = []
    runtime = AgentRuntime(
        CacheModel(metrics), NoopTools(),
        [{"role": "system", "content": "sys"},
         {"role": "user", "content": "task"}],
        policy=AllowAllPolicy(),
        hooks=RuntimeHooks(on_event=events.append),
    )
    result = runtime.run()
    assert result.status == RunStatus.COMPLETED
    summaries = [event for event in events if event.kind == "run_summary"]
    assert len(summaries) == 1
    return summaries[0].payload


def test_run_summary_records_cached_input_tokens():
    payload = _summary({"cache_read_tokens": 80})
    assert payload["cache_read_tokens"] == 80
    assert payload["cache_hit_rate"] == 0.8


def test_run_summary_keeps_cache_unknown_when_provider_omits_it():
    payload = _summary({"ttft_seconds": 0.25})
    assert payload["cache_read_tokens"] is None
    assert payload["cache_hit_rate"] is None
