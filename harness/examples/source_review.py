"""兼容旧示例入口。取证、续写和复核均由 SDK 执行。"""
from oi_core import AgentRuntime, RuntimeHooks
from oi_core.evidence import Read, SPECS, SourceReview


def review_sources(model, sources, question, *, on_event=None):
    runtime = AgentRuntime(model, sources=sources,
                           messages=[{"role": "user", "content": question}],
                           hooks=RuntimeHooks(on_event=on_event) if on_event else None)
    result = runtime.run()
    return result, runtime.answer_text, runtime.evidence_errors
