# 通用运行时契约

本文说明 `harness/src/oi_core/` 对外提供的执行内核契约。`oi_core` 不导入领域模块，领域通过 `TaskAdapter`、`DomainCapabilities` 和 `oi_core.adapters` 入口组接入。具体实现模块、轮次循环和上下文压缩规则以源码为准，本文固定调用边界和公开数据结构。

## 版本与公开面

`oi_core.versions` 公开 `SDK_VERSION`、`HARNESS_VERSION` 和 `SCHEMA_VERSIONS`。当前 SDK 版本为 `0.2.0`，harness 版本为 `1.0.0-rc2`，运行时存储 schema 版本为 12，检查点和子任务契约版本均为 1。`oi_core.__init__` 导出运行入口、任务契约、结果契约、工具、策略、技能、压缩、验证器和存储类型。

领域适配器可以通过包元数据入口组 `oi_core.adapters` 注册工厂。`discover_adapters()` 读取入口组，`load_adapter()` 加载对象，`validate_adapter()` 和 `assert_adapter_contract()` 检查适配器是否符合运行契约。领域适配器也可以直接实例化并传入 `TaskDriver`，不要求注册。

## 运行与结果契约

`SessionSpec` 定义会话身份与初始配置。`RunRequest` 定义一次幂等请求，字段为 `request_id`、`session_id`、`operation`、`input_text`、`max_turns`、`max_request_attempts`、`max_model_tokens`、`timeout_seconds` 和 `contract_version`。`operation` 取 `send` 或 `steer`。请求预算字段为空时表示该维度不设上限。`timeout_seconds` 为正数，实际到期后由运行时协作式检查并取消。

`RunResult` 描述一次运行终态，包含 `status`、消息列表、轮次、工具调用和结果、错误文本、`run_id`、`request_attempts`、token 用量和 `usage_complete`。`RunStatus` 包含 `completed`、`max_turns`、`budget_exceeded`、`cancelled`、`deadline_exceeded`、`model_error`、`protocol_error`、`persistence_error`、`needs_reconciliation`、`waiting_approval`、`runtime_error`、`incomplete`、`blocked`、`empty`、`stop_hook_prevented` 和中断细化状态。`COMPLETED` 不得携带错误文本。运行终态不表示领域验收通过。

`DomainOutcome` 单独表示领域结论，字段为 `domain`、`task_id`、`status`、`authority`、`evidence_refs`、`reason` 和 `contract_version`。允许的状态为 `not_evaluated`、`accepted`、`rejected`、`needs_review`、`needs_reconciliation` 和 `failed`。`accepted` 要求权威方属于 `human`、`host_receipt` 或 `automated_check`，并且 `evidence_refs` 非空且不含重复项。`RunRequest`、`RunResult`、`DomainOutcome` 和 `RunStatus` 在构造时校验字段、版本和取值。

`deadline_is_cooperative` 当前为 `True`，`deadline_hard` 为 `False`。截止时间不会抢占进行中的模型调用，运行时在轮次边界、请求和工具协作点检查是否到期。取消事件由调用方设置，运行时在相同协作点检查。

## TaskAdapter 与 TaskDriver

`TaskAdapter` 是领域任务接口。适配器提供三个标识 `session_id`、`task_id` 和 `request_id`，并实现 `task_budget()`、`task_deadline()`、`build_runtime(*, cancel_event=None, resume_plan=None)`、`handle_result(result)` 和 `handle_skip()`。可选回调包括 `on_cancelled()`、`on_stale_generation()` 和 `before_task_commit(task_id, expected_generation, decision)`；最后一个回调在条件任务写入前执行，供需要跨介质恢复意图的适配器原子保存受限快照，未实现时保持空操作。可选属性 `subtask_refs` 返回该任务派发的子运行引用。适配器可以实现接口而不继承基类。

`TaskDriver(store, adapter, *, cancel_event=None, diagnostics=True)` 负责持久任务状态和一次工作单元的生命周期。驱动按 `session_id` 和 `request_id` 查找任务，新建任务时写入预算快照和期限，`resume=True` 时请求新代次并读取恢复计划。驱动调用 `build_runtime()` 取得尚未运行的内核实例，调用其 `run()`，再把 `RunResult` 交给 `handle_result()`。适配器返回 `TurnDecision(stop, task_status, reason, checkpoint_ref)` 决定是否继续、任务状态和证据位置。`build_runtime()` 返回 `None` 时，驱动跳过内核调用并调用 `handle_skip()`。

驱动只在当前代次仍持有任务所有权时写入结果。任务被取消、被新代次取代或需要等待审批与对账时，驱动停止当前工作单元并写入对应状态和诊断事件。`before_task_commit` 若抛出异常，任务写入不会执行，调用方应按失败或对账处理。Durable Goal 在该钩子中保留首次 `TurnDecision.task_status`，并把 Goal 后处理预览单独放入 `desired_state`；两者可以不同，恢复时只用前者确认 SQLite 提交，再应用后者并清除 pending，不把 Goal 状态改回任务状态。`resume=True` 不绕过条件写入。`allow_finished=True` 允许已完成任务进入新代次，仍不允许旧代次结果覆盖新状态。适配器声明 `resume_plan` 形参时，驱动传入 `cancel_event` 和 `resume_plan` 两个关键字参数；未声明时只传入 `cancel_event`。

## AgentRuntime

`AgentRuntime` 在构造时接收模型适配器、工具执行器、初始消息和关键字参数。`RuntimeDeps` 可以集中提供模型、工具、`call_model`、压缩函数、生命周期钩子、领域能力和模型能力；`RuntimeDeps.from_inputs()` 装配默认依赖。显式参数与 `deps` 同时存在时，显式参数优先。`model` 和 `tools` 至少通过其中一种方式提供。

常用构造参数和默认值如下：

| 参数 | 默认值或行为 |
| --- | --- |
| `tool_specs` | `oi_core.tools.TOOL_SPECS` |
| `max_turns` | `0`，表示不设轮次上限 |
| `max_request_attempts` | `None`，表示不设请求尝试上限 |
| `max_model_tokens` | `None`，表示不设模型 token 上限 |
| `context_window_tokens` | `None`，可由模型能力或参数解析 |
| `compact_budget_tokens` | `None`，表示按上下文窗口和比例计算 |
| `max_parallel_tools` | `10` |
| `auto_compact_ratio` | `DEFAULT_AUTO_COMPACT_RATIO`，当前值为 `0.8` |
| `max_output_continuations` | `2` |
| `compact_keep_min_tokens` | `10000` |
| `micro_compact_min_saved_tokens` | `256` |
| `auto_compact_max_consecutive_failures` | `3` |
| `max_arbitrations` | `1` |
| `max_stop_reinjections` | 每次运行最多回注 3 次，0 表示禁止回注 |
| `diagnostics` | `True` |
| `repair_oversized_batches` | `False` |

`run()` 驱动一轮或多轮模型与工具交互并返回 `RunResult`。运行时生命周期对象进入终态后不可重入。继续同一会话时应保留消息并构造新的运行实例。异常、模型协议错误、持久化失败、预算耗尽、取消和等待审批分别归入对应的 `RunStatus`。运行结束后只能通过新的实例继续会话。

模型响应只通过 `NextAction.CONTINUE` 进入下一轮，或通过 `NextAction.STOP` 收尾。停止检查被拦截时，同一反馈和原答没有新增成功工具输出就停止，达到回注上限也返回 `STOP_HOOK_PREVENTED`。取消和截止时间优先。此上限独立于工具轮数和模型请求预算。工具名和输出相同视为重复，未进行语义等价推断。

`RuntimeHooks` 提供 `before_model`、`on_event`、`on_response`、`after_response`、`after_results`、`before_tool`、`after_tool`、`before_stop`、`on_stop`、`on_failure`、`on_session_start`、`on_user_submit`、`before_compact` 和 `after_compact` 回调。`before_tool` 与 `before_stop` 返回决策，其余回调记录观察或修改上下文。`hook_timeout_seconds` 默认 `2.0`。

成功完成后可用 `child = runtime.followup("继续核对", sources=snapshot)` 构造下一次运行，再调用 `child.run()`。普通工具模式省略 `sources`。仅用于同一信任范围内顺序续聊，历史深拷贝，复用适配器、工具、钩子和权限，保留会话和追踪标识。快照模式要求再次提供相同文件和行内容，可见且有成功回执的原文才可复用。改变权限、模型或源码请开新会话。默认沿用轮数、请求与 Token 上限，计数重新开始。截止时间、持久化和其他运行参数按需重新传入。

`RunEventStream.pause()` 暂停消费，不中断在途工具。暂停时 `next(timeout)` 也遵守超时，超时不取走待消费事件。消费恢复后继续按顺序读取。调用方应持续消费以释放背压，再取 `result()`。未启动就关闭的流调用 `result()` 会立即报错。关闭已结束的流不会设置共享取消标志。

## 工具、策略与压缩

`TOOL_SPECS` 定义内核识别的九类工具：`bash`、`bash_batch`、`read_file`、`read_files`、`write_file`、`browser`、`oob`、`mcp` 和 `send_message`。规格对象 `ToolSpec` 声明输入契约、输出上限、只读或可并行属性、网络属性、副作用类型、能力标签和微压缩属性。`validate_tool_call()` 在调度前检查参数和调用数量，单个模型响应超过安全调用数时拒绝整批调用。

`ToolPolicy` 与 `CapabilityPolicy` 决定工具调用是否允许、需要审批或拒绝。策略决策、审批凭据和待审批调用随运行记录保存。工具执行结果包含调用标识、状态、内容、错误和副作用信息。存在不确定副作用时运行不会把该调用视为可安全重放，恢复路径会进入对账。

上下文处理分为微压缩、自动压缩和窗口适配。`compact_messages()`、`micro_compact_messages()`、`maybe_auto_compact_messages()` 和 `compact_messages_to_fit()` 是主要入口。保留策略按 token 预算、最近消息、高价值 token 和领域策略选择内容。压缩器、窗口适配器和模型能力可以在构造时注入。压缩事件和前后消息摘要写入事件账本。

## 领域能力

`DomainCapabilities` 有五个可选字段，均为 `None` 时表示该领域不提供额外信息。

| 字段 | 输入 | 用途 |
| --- | --- | --- |
| `ledger_weights` | 工作区路径 | 返回笔记文本到外部权重的映射 |
| `note_summary` | 工作区路径 | 返回有界的持久笔记摘要 |
| `world_state` | 工作区路径 | 返回运行中发现的世界状态简报 |
| `value_extractor` | 一段文本 | 返回该领域的候选高价值 token |
| `retained_values` | 无 | 返回跨压缩保留值策略 |

能力方法抛出异常、返回错误类型或返回空结果时，内核按空结果继续运行。`capabilities_from_parts()` 用普通回调构造能力集合，`default_capabilities()` 返回空集合。

## 持久化、事件与恢复

`SQLiteRuntimeStore` 保存会话、消息、运行、事件、工具调用、审批、检查点和任务记录。当前 schema 版本为 12，连接启用 WAL 和 `synchronous=NORMAL`，写事务由存储接口提交。运行事件先写入缓冲，再按批次提交；事件类型包括 `run_started`、`model_started`、`model_completed`、`context_compacted`、`tool_started`、`tool_completed`、`run_finished`、`run_summary`、`run_stopped` 和 `run_waiting_approval`。事件负载带运行标识、轮次和必要的结果摘要。

检查点记录轮次、消息位置、预算、待审批和未完成工具调用。`SQLiteRuntimeStore` 提供恢复计划查询，`TaskDriver` 在 `resume=True` 时先检查未完成调用和待审批状态，再决定是否装配运行时。存储层保证条件写入、代次切换、工具调用状态迁移和审批记录在一个事务边界内完成。存储实现本身不执行领域动作，领域影响由适配器和工具执行器负责。

## SDK 展示事件

对 RunEventStream 中的 RuntimeEvent 调用 `oi_core.presentation.present(event)`。按返回的类型分派，未知或格式错误的事件返回 None。诊断及扩展仍可使用原始事件。只消费一路增量，避免同时订阅适配器回调和 SDK 增量产生重复文本。

按 MessageDelta.message_id 暂存正文和推理，MessageCommitted 确认该草稿，MessageTombstone 仅撤销同 ID 草稿。工具调用按 call_id 关联。BatchSummary 在一批工具结果写入历史后生成，只汇总名称、数量与状态，不包含工具正文，不进入模型上下文。它不能替代工具结果或审批。

实时展示按事件 sequence 排序。控制事件写日志失败时可收到 persisted=false，日志游标与实时序号不同时查看 journal_sequence。RunSummary 用于展示，最终运行结果仍从 stream.result() 获取。

## 测试入口

运行时契约的回归和属性测试位于 `harness/verification/tests/`，主要文件包括 `test_agent_runtime.py`、`test_agent_runtime_engine.py`、`test_task_driver.py`、`test_package_boundaries.py` 和 `test_arch_guard.py`。在仓库根目录执行 `python -m pytest harness/verification/tests -q`。离线验收使用 `python -B -m harness.tools.offline_acceptance`，它使用合成模型和工具覆盖运行时、工具执行、检索、规划、合作、验证、证据链和长期状态八个等级。真实模型与平台验证不包含在这两个入口中。
