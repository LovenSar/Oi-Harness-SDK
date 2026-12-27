# SDK 消融实验

测量五个能力开关对有效性、高效性与鲁棒性的影响。只使用内核公开契约与
`AgentRuntime` 的注入参数，不修改 `oi_core/` 与既有测试。

```bash
python -m harness.verification.bench.ablation            # 每个配置重复 3 次，取中位数
python -m harness.verification.bench.ablation --quick    # 每个配置重复 1 次
python -m harness.verification.bench.ablation --repeats 5 --out _temp/bench/results
```

结果写入 `_temp/bench/results/ablation-<timestamp>.json`，同时在 stdout 打印 Markdown 表格。
`_temp/bench/results/` 是生成目录，不纳入提交。

## 固定任务

进程内的确定性任务，不访问网络、不读写真实文件：

1. 模型发起三次 `lookup` 工具调用，每次返回约 1.4 KB 的合成文本；
2. 模型发起一次 `commit` 写入调用；
3. 模型返回 `FLAG{ablation_done}`。

任务成功指运行状态为 `completed`、四个工具结果全部为 `completed`，且最终
assistant 文本包含上述标记。模型与工具都是固定脚本，因此同一配置的差异只
来自运行时路径，而非模型随机性。

## 消融因子

| 因子 | 开启 | 关闭 |
|---|---|---|
| `capabilities` | `DomainCapabilities` 五个钩子全部提供：账本权重、笔记摘要、世界状态、取值提取、跨压缩保留策略 | `default_capabilities()` |
| `compaction` | 设置上下文窗口与压缩预算，启用 micro/auto/to_fit 路径 | 不设置窗口，压缩路径不进入 |
| `budget` | `RequestAttemptBudget(max_attempts=5, max_tokens=30000)` | 无请求预算 |
| `approval` | 写入能力要求审批，且提供精确到调用的预授权 | `AllowAllPolicy` |
| `receipt` | 挂载进程内 `RuntimeJournal`，记录事件序列与运行结果回执 | 不挂载 journal |

配置集用 `itertools.product` 枚举 2^5 后只保留有意义的组合，共 7 个：
全开、逐项关闭 5 个、全关。审批开启时 `commit` 走真实的
`require_approval` 到 `explicit_approval` 授权路径，因此全开配置仍能完成任务。

## 指标

每次重复记录：

- `wall_seconds`：`runtime.run()` 的墙钟耗时；
- `turns`：运行轮次，来自 `RunResult.turns`；
- `model_calls`：模型适配器被调用的次数；
- `input_tokens` / `output_tokens`：模型适配器上报的用量累计；
- `tool_calls`：落定的工具结果数；
- `tool_errors`：状态不为 `completed` 的工具结果数；
- `compactions`：本轮运行出现的 `context_compacted` 事件数；
- `receipt_events`：回执账本记录的事件数（关闭时为 0）；
- `success`：上述固定任务成功判据；
- `status` / `error_kind`：运行终态与内核错误分类。

JSON 中每个配置给出逐次重复、数值中位数、成功率、终态计数与错误种类集合。

## 测量局限

- 模型是进程内 fake，不包含真实网络延迟、限流与重试；`wall_seconds`
  只反映本地执行路径的相对开销，不能外推到真实服务。
- token 用量由 fake 模型按请求 JSON 字节数估算后上报，不是真实 tokenizer
  计数；`budget` 因子的 token 口径只能用于配置间比较。
- 回执账本是进程内实现，没有 SQLite 落盘与 fsync 成本；`receipt` 因子
  衡量的是 journal 调用路径，不代表持久化开销。
- 审批因子使用预置授权，不包含人工等待或恢复流程。
- 固定任务只覆盖一条成功路径；压缩阈值、输出长度与工具形态都是刻意选择，
  其他任务形态可能得到不同结论。
- 默认 3 次重复的中位数只能压低本机噪声，不能构成统计显著性结论。
- `capabilities` 的摘要注入发生在上下文窗口适配路径内；关闭 `compaction`
  时该副作用不会出现，因此两个因子存在结构性交互。

## 意图稀疏三臂离线夹具

```powershell
$env:PYTHONPATH = "harness/src"
python -m harness.verification.bench.intent_sparsity --out _temp/intent-sparsity
```

该夹具固定同一授权工程的四个小闭环，比较`full_intent`、`necessary_projection`和`wrong_delete`三臂。结果记录小闭环完成率、合并正确率、工具成功率、隐私泄漏、安全属性保持、估算输入Token和拒答分类。它是离线确定性证据，不代表真实SVIP模型性能。真实服务批次必须另行记录模型、Prompt档案、预算、Token、耗时和原始日志。
