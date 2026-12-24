# 附录C　运行参数速查表

这份表给直接使用 Python SDK 的读者。默认值对应本书版本的 [AgentRuntime 构造器](../../harness/src/oi_core/engine/runtime.py#L446)和 [RunEventStream 构造器](../../harness/src/oi_core/engine/streaming.py#L936)。入口、请求对象、模型能力和显式配置都可能改变实际取值。排查已有程序，先看它传了什么，再找默认值。

## C.1 一次运行最少需要什么

| 参数 | 默认 | 生效位置与注意事项 |
|---|---|---|
| `model` | `None` | 可由 `deps.model` 补齐，最终需要模型 |
| `tools` | `None` | 一般提供工具执行器，快照模式由运行时装配 |
| `messages` | `None` | 当前消息历史，未提供时按空列表处理，快照模式会加系统指引 |
| `deps` | `None` | [只为相应的缺省参数补值](../../harness/src/oi_core/engine/runtime.py#L517)，显式对象优先 |
| `sources` | `None` | 提供非空的文件名与文本映射；不得再混入其他执行器或自定义规格 |
| `tool_specs` | `TOOL_SPECS` | 规格定义见[附录B](B-工具清单.md)，会话中的实际可用工具还受执行器、授权等约束 |
| `policy` | `None` | 普通路径缺省采用[空能力集](../../harness/src/oi_core/engine/runtime.py#L775)，快照路径有[专门的只读装配](../../harness/src/oi_core/engine/runtime.py#L550) |
| `hooks`、`journal` | 均为 `None` | 传入自定义钩子或日志实现。未传日志时不能依靠这个参数恢复持久状态 |
| `capabilities` | `None` | 领域能力，如压缩保留策略 |
| `model_capabilities` | `None` | 模型能力信息，与上一项分开处理 |

## C.2 怎样限制运行

| 参数 | 默认 | 限制对象 |
|---|---:|---|
| `max_turns` | `0` | 主循环轮数，0不设置固定轮数上限 |
| `max_request_attempts` | `None` | 模型请求尝试预算，可以设为0，含义与 `max_turns=0` 不同 |
| `max_model_tokens` | `None` | 模型用量预算，需考虑预留和结算 |
| `request_budget` | `None` | 直接注入预算对象，不能再同时传上述两项单独预算 |
| `deadline` | `None` | 单调时钟上的有限绝对时刻。要表达从现在起30秒，使用 `time.monotonic() + 30` |
| `cancel_event` | `None` | 可提供共享取消信号，运行中的各环节需要配合停止 |
| `max_parallel_tools` | `10` | 并行执行的上限，仍要通过并发判定和授权 |
| `max_output_continuations` | `2` | 输出被截断后允许的续写次数，不能把残缺的工具响应当成可执行批次 |
| `max_stop_reinjections` | `3` | 停止被拦截后反馈回注的上限，重复反馈和无进展可能更早停止 |
| `max_arbitrations` | `1` | 配置仲裁器且满足分支要求时，限制仲裁次数 |

### 哪些组合在构造期就会失败

看[请求身份检查](../../harness/src/oi_core/engine/runtime.py#L111)、[限制冲突检查](../../harness/src/oi_core/engine/runtime.py#L132)和[适配器检查](../../harness/src/oi_core/engine/runtime.py#L234)。

- `RunRequest` 契约能表示 `send` 和 `steer`。用它启动新的 `AgentRuntime` 时只能用 `send`。活动输入要能在 `start_messages` 中找到对应用户文本，会话及输入标识也要匹配。
- `run_request` 不能与 `request_budget` 同用。请求里已经有 `timeout_seconds` 时，不能再传一个显式 `deadline`。前者是相对时长，[构造时转换成截止时刻](../../harness/src/oi_core/engine/runtime.py#L176)。
- 指定尝试数、模型用量、上下文窗口或截止时刻时，适配器需要 `complete_with_context`。模型用量或窗口限制还要求 `estimate_request_tokens`，显式窗口还要求正整数 `output_token_limit`。

**快速判断。** [最小回显模型](../../harness/examples/minimal_adapter/__init__.py#L24)实现了 `complete` 和 `format_tool_results`，缺少 `complete_with_context` 和请求用量估算器。拿它练习单轮运行没问题。要实验带窗口的请求，先准备具备相应接口的适配器。仅仅加大轮次上限无法补齐缺失的方法。

## C.3 上下文和压缩

| 参数 | 缺省值或回退值 | 读数方法 |
|---|---:|---|
| `context_window_tokens` | `None` | 没有在这里显式指定窗口，仍需查能力解析结果 |
| `compact_budget_tokens` | `None` | 有窗口时[取显式预算和窗口的较小值](../../harness/src/oi_core/engine/runtime.py#L1244)，仅设置预算[不会开启窗口适配](../../harness/src/oi_core/engine/loop.py#L1627) |
| `auto_compact_ratio` | [0.8](../../harness/src/oi_core/context/_core.py#L961) | 主动压缩触发比例。判断停止条件请看[第7章](../第二部分-核心系统篇/07-上下文管理与压缩.md) |
| `micro_compact_min_chars` | 200000 | 缺省时可由 `OI_MICRO_COMPACT_MIN_CHARS` 提供 |
| `micro_compact_keep_recent` | 8 | 缺省时可由 `OI_MICRO_COMPACT_KEEP_RECENT` 提供 |
| `micro_compact_idle_secs` | 300 | 缺省时可由 `OI_MICRO_COMPACT_IDLE_SECS` 提供 |
| `micro_compact_min_saved_tokens` | 256 | 有相应用量估计时，低于净节省门槛可撤销本次微压缩 |
| `compact_keep_recent_tokens` | `None` | 未显式指定按 Token 保留的近期量，不能只看这一项判断最终保留内容 |
| `compact_keep_min_tokens` | 10000 | 只在设定 `compact_keep_recent_tokens` 后参与计算，[取两者较大值](../../harness/src/oi_core/engine/context_prep.py#L141) |
| `auto_compact_max_consecutive_failures` | 3 | 主动压缩连续失败保护，与请求溢出恢复分开 |

微压缩的三个环境变量见[缺省值解析](../../harness/src/oi_core/engine/runtime.py#L287)。表里列的是未显式传参且没有环境覆盖时的回退值。想理解某条请求实际采用了什么预算，再查[上下文准备](../../harness/src/oi_core/engine/context_prep.py#L150)。

## C.4 事件与投递

前两项传给 `AgentRuntime`，后四项传给 `RunEventStream`。

| 参数 | 默认 | 作用 |
|---|---:|---|
| `diagnostics` | `True` | 是否启用运行诊断。关闭诊断仍可有正文、工具和草稿控制事件 |
| `event_batch_size` | `1` | 事件写入批量，1关闭这层缓冲，不控制模型每次输出几个字 |
| `capacity` | 100 | 投递队列尝试腾出位置的容量 |
| `hard_limit` | 1000 | 触发异常溢出保护的硬上限 |
| `credit_window` | 32 | 阻塞投递可以领先消费者的数据额度 |
| `include_signals` | `True` | 消费时是否返回 `FeedSignal` |

[构造检查](../../harness/src/oi_core/engine/streaming.py#L120)要求三个容量相关参数为正整数，并满足 `credit_window ≤ capacity ≤ hard_limit`。如果把 `capacity` 单独改成8，默认额度32就会超出容量。慢消费者实验可以参考[容量8、额度2、硬上限50的现有测试](../../harness/verification/tests/test_streaming_kernel.py#L508)。

## C.5 四个看起来相似的数

```text
max_turns                模型和工具可以来回几轮
max_request_attempts     模型请求可以尝试几次
max_parallel_tools       一次可并行安排多少工具
credit_window            消费者尚未取走多少数据时，生产者要等
```

第15章的助手在第一次读取之后停下，先看 `max_turns`。程序还在等待消费第一批事件，先看谁在调用 `next`。把两个上限一起调大，即使症状消失，也很难知道究竟是哪一个起了作用。

[附录B　工具清单](B-工具清单.md) · [返回目录](../README.md) · [附录D　术语表](D-术语表.md)
