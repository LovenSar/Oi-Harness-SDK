# 最小 adapter 示例

一个不依赖外部模型、不注册工具的回显领域，用来演示 SDK 的接入方式。

```bash
python -m pip install -e .
python -m harness.examples.minimal_adapter
# echo: hello sdk
```

核心只有三件事：

1. `EchoAdapter` 实现 `TaskAdapter` 的 `task_budget`、`task_deadline`、`build_runtime`、`handle_result`、`handle_skip`。
2. `build_runtime` 返回一个配置好的 `AgentRuntime`。
3. `handle_result` 把 `RunResult` 翻译成 `TurnDecision`，驱动决定是否继续。

adapter 作者可以在自己的测试里调用 `oi_core.validate_adapter(adapter)`，空列表表示结构满足契约。
