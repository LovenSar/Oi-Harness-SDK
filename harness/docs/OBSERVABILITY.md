# Oi-CTF-Harness 运行可观测性

本文说明 Oi-CTF-Harness 本地聊天智能体在一次运行中记录什么、谁产生、谁消费、前端如何呈现，以及新增探针时应遵守的边界。

设计目标不是复制外部产品的界面，而是让一次失败运行可以在不重跑、不读日志、不猜时间线的前提下定位到具体阶段。当前实现围绕四个约束展开：

1. 运行时事件账本是唯一事实来源。
2. 每个探针由一个明确的生产者写入。
3. 诊断和指标由投影从事件计算，不维护第二份账本。
4. 前端只负责呈现和导航，不重新解释业务语义。

## 1. 事实来源

所有运行探针写入 `events` 表，与既有的 `model_started`、`tool_started`、`run_stopped` 等事件共用同一个序列、同一个 `run_id` 和 `turn_id`。不存在独立的指标表或调试日志表。

```
Runtime / LocalChatTaskAdapter
        │  RuntimeEvent(kind, turn_id, payload)
        ▼
SQLite events ──► session_trajectory() ──► 诊断 / 指标 / 轮次与工具投影
        │
        └────────► /api/sessions/{id}/trajectory ──► 轨迹页
```

读取接口为 `GET /api/sessions/{id}/trajectory`，`harness/tools/local_chat_trace.py` 中的 `session_trajectory()` 负责生成该视图。接口返回 `runs`、`diagnostics` 和 `metrics`。旧的会话没有新探针时仍可读取，缺失字段按空值处理。

## 2. 事件分类

探针载荷统一使用 JSON 安全值。`harness/src/oi_core/observability/probes.py` 提供通用约束，CTF 专有探针位于 `harness/src/adapters/ctf/probes.py`：

- `safe_metrics` 删除 NaN、无穷值和非 JSON 类型，键最多保留 40 个、键名截断到 64 字符，字符串截断到 500 字符，列表最多保留 20 项。
- `message_shape` 只统计消息数量、字符数、角色分布、工具结果数量与系统提示词摘要。
- `ctf_action_probe` 由 CTF 适配器实现，从命令和输出中提取平台动作，不推断未出现的结果。

| 事件 | 生产者 | 主要字段 | 主要消费者 |
|---|---|---|---|
| `model_started` | `harness/src/oi_core/engine/loop.py` | `turn`、`message_count`、`message_chars`、`role_counts`、`tool_result_count`、`system_sha256`、`estimated_request_tokens`、`context_window_tokens`、`output_token_limit`、`micro_compacted`、`compacted` | 轮次头、上下文峰值、系统提示词漂移诊断 |
| `model_completed` | `harness/src/oi_core/engine/loop.py` | `duration_seconds`、`ttft_seconds`、`finish_reason`、`incomplete`、`request_attempts`、`input_tokens`、`output_tokens`、`tool_calls`、`tool_names`、`metrics` | 模型耗时、TTFT、重试与截断诊断、解析诊断 |
| `context_compacted` | `harness/src/oi_core/engine/loop.py`、`harness/tools/local_chat.py`（`LocalChatTaskAdapter`） | `trigger`、原始/压缩后的消息数与字符数、`cleared_tool_results`、`context_window_tokens` | 压缩徽章、上下文诊断 |
| `tool_started` | `harness/src/oi_core/engine/loop.py` | `call_id`、`name`、`ordinal` | 工具行起止时间 |
| `tool_completed` | `harness/src/oi_core/engine/loop.py` | `call_id`、`name`、`status`、`error`、`duration_seconds`、`output_chars`、`artifact_uri`、`side_effect_unknown` | 工具行、失败/未知副作用/落盘诊断 |
| `run_summary` | `harness/src/oi_core/engine/loop.py` | 状态、停止原因、轮数、工具数、请求次数、token、总耗时、模型耗时、工具耗时、压缩次数、TTFT 均值 | 运行摘要、时间条、运行级指标 |
| `guard_observation` | `harness/tools/local_chat.py`（`RunProgressGuard` 与 `LocalChatTaskAdapter`） | `reason`、`no_progress`、`count`、`new_flags`、`notes_changed`、`benchmark_action`、`file_written` | 停滞诊断、轮次证据 |
| `guard_reflection` | `harness/tools/local_chat.py`（`LocalChatTaskAdapter`） | `reason`、`no_progress` | 停滞诊断 |
| `guard_stop` | `harness/tools/local_chat.py`（`LocalChatTaskAdapter`） | `reason` | 运行终止诊断 |
| `ctf_action` | `harness/tools/local_chat.py`（`LocalChatTaskAdapter`） | `action`、`challenge`、`ok`、`response_code`、`message`、`duplicate`、`invalid_state`、`flag_candidates`、`submitted_flag`、`score` | CTF 诊断、FLAG 计数、CTF 过滤 |
| `steer_injected` | `harness/tools/local_chat.py`（`LocalChatTaskAdapter`） | `chars`、`preview` | 原始事件、转向上下文 |

既有事件仍进入同一视图，并参与诊断：

- `runtime_error`
- `model_blocked`
- `empty_response`
- `budget_exceeded`
- `context_window_exceeded`
- `needs_reconciliation`
- `turn_limit`
- `run_stopped`
- `tool_authorization` 与 `tool_authorization_rechecked`

## 3. 严重级别

原始事件不写 `severity` 字段。严重级别由投影按事件语义固定映射，前端不再猜测。

| 级别 | 含义 | 典型来源 |
|---|---|---|
| `error` | 运行停止、工具副作用未知、策略拒绝、平台状态非法 | `guard_stop`、`runtime_error`、`budget_exceeded`、`needs_reconciliation`、`tool_authorization(deny)`、`ctf_action(invalid_state)` |
| `warn` | 运行继续，但已出现需要解释的异常 | 工具失败、重试、截断、解析修复、压缩过重、重复提交、非 `completed` 的 `run_summary` |
| `info` | 有诊断价值但属于正常过程 | 成功提交 FLAG、未达停滞阈值的观察、轻微压缩 |

严重级别只描述日志记录，不改变运行控制。运行是否停止仍由运行时状态、预算和停滞守卫决定。

## 4. 诊断规则

诊断由 `harness/tools/local_chat_trace.py` 的 `_event_diagnostics` 生成。当前规则：

| 类别 | 触发条件 |
|---|---|
| `parse` | `metrics.parse.repaired` 为真，或模型回复未解析出工具调用 |
| `model` | `request_attempts > 1`，`finish_reason == "length"`，或模型被阻止/返回空响应 |
| `tool` | 工具状态为 `failed` / `unknown`，副作用未知，输出已落盘且模型只看到预览，或事件为 `needs_reconciliation` 需要人工核对 |
| `ctf` | 重复提交、非法状态、成功提交 |
| `context` | 自动压缩或微压缩接近上下文窗口，压缩后字符数低于一半，或单轮消息数大幅增长；系统提示词在同一运行内变化 |
| `guard` | 停滞观察、退一步提醒、停滞终止 |
| `run` | 非 `completed` 运行结束、轮数上限、截止时间停止 |
| `budget` | token 或请求预算耗尽 |
| `policy` | 工具调用被拒绝或需要人工批准 |

诊断列表最多保留 1000 条，超出时保留最近的记录。诊断按 `sequence` 升序保存，前端按 `sequence` 或时间升序呈现，不按严重级别重排。每条诊断带有 `sequence`，前端据此定位到原始事件。

## 5. 指标口径

运行级指标优先读取 `run_summary`。旧会话没有该事件时，从轮次事件和运行记录回退计算。

- `duration_seconds`：运行起止时间。
- `model_seconds`：模型请求耗时之和。
- `tool_seconds`：工具执行耗时之和。串行和并行批次都按单次调用计时。
- `ttft_seconds_avg`：`model_completed.ttft_seconds` 的算术平均。
- `ttft_seconds_p50`：TTFT 样本的中位数；样本为空但存在 `ttft_seconds_avg` 或回退平均值时使用该平均值，两者都不存在时为 `null`。
- `model_seconds_p50` / `model_seconds_p95`：单次模型调用耗时分布。
- `tool_seconds_p50` / `tool_seconds_p95`：单次工具调用耗时分布。
- `input_tokens` / `output_tokens`：提供方报告的 token；缺失时保留 `null`，不使用字符数冒充。
- `request_attempts`：提供方请求次数，包含重试。
- `tool_calls`、`turns`、`compactions`：运行计数。
- `errors`：该范围内 `error` 级诊断数量。
- `diagnostics`：该范围内诊断总数。

模型适配器默认使用流式响应（`OI_WEB_STREAM=1`）。`ttft_seconds` 记录从请求开始到收到首个含内容、推理或工具调用的解析块的时间；非流式响应将 `ttft_seconds` 记为 `null`，不把完整响应等待时间记作 TTFT。文档和界面保留“TTFT”这一名称。

token 用量缺失时不估算、不补零。`usage_complete` 为假表示至少一侧的 token 统计不完整。

### 意图稀疏量化

Goal 的稀疏语义不是把上下文任意截短，而是把当前闭环所需的字段投影给工程师。当前实现可复核的最小集合来自 `IntentSlice.sparse_projection()` 和 `GoalContractBundle.engineer_projection()`：`objective`、`authorization_scope`、`prohibitions`、`acceptance`、`evidence_refs`、`unresolved`、`next_action`、`generation`、`checkpoint_ref`、工具/路径白名单、Binary rubric 与 `required_evidence`。原始工具输出仍通过事件或摘要引用，不直接并入工程师投影。

| 指标 | 单位 | 计算公式 | 证据位置 | 状态 |
| --- | --- | --- | --- | --- |
| `projection_field_retention` | 比例 | `保留的必需字段数 / 7`，必需字段为目标、当前步骤、验收、授权、禁项、证据引用、下一步 | `IntentSlice.sparse_projection()`、`engineer_projection()` | 已实现字段，报告计算 |
| `authorization_integrity` | 比例 | `投影中保留且与封套一致的授权工具/路径数 / 原授权工具/路径数` | `EngineerTaskEnvelope`、`tool_allowlist`、`path_allowlist` | 已实现字段，报告计算 |
| `evidence_integrity` | 比例 | `投影中保留的证据引用数 / 当前验收所需证据引用数` | `evidence_refs`、`required_evidence`、BinaryGrade | 已实现字段，报告计算 |
| `context_sparsity_ratio` | 比例 | `1 - projected_input_tokens / source_context_tokens` | `ContextHandoff.uncached_input_tokens`、请求 Token；缺一侧为 `null` | 实验性，当前不统一发射 |
| `intent_coefficient` | 比例 | `projection_field_retention × authorization_integrity × evidence_integrity` | 上述三项及其原始事件引用 | 实验性报告指标，不参与路由或放行 |

`projection_field_retention` 的分母固定为7，避免把可选的 `unresolved` 或 `checkpoint_ref` 当成所有任务都必须存在。分母中的授权和禁项必须是非空语义，空字符串不能算保留。`context_sparsity_ratio` 只有在原始上下文和实际发送 Token 都有独立记录时才计算，不能用字符数冒充 Token，也不能把 Provider 缓存 Token重复计入输入量。

示例报告可以这样表达，数值只代表一次投影：

```json
{
  "projection_field_retention": 1.0,
  "authorization_integrity": 1.0,
  "evidence_integrity": 0.5,
  "context_sparsity_ratio": null,
  "intent_coefficient": 0.5,
  "evidence_refs": ["path_allowlist", "tool_success"]
}
```

示例中的 `intent_coefficient` 是审计报告的可复算系数，不是当前 SDK 的运行时字段。当前 Web 页面能直接呈现 Goal 状态、代次、`ContextHandoff` 的模式、上下文摘要哈希、窗口占比和 Token 字段；页面尚未统一渲染上述五个量化字段时，必须标为“实验性/待接入”，不能把报告计算值写回事件账本。任何投影都要保留 `prompt_profile_id`、版本、模板哈希和 `generation`，这样不同模型或不同提示模板的结果不会被误当成同口径横比。

## 6. 前端视图

轨迹页把同一份投影拆成六个互补视图：

1. 运行摘要卡。显示状态、停止原因、轮数、工具数、模型/工具耗时、TTFT、token、压缩次数、错误数和 FLAG 数。
2. 运行时间条。按模型、工具和其他时间分段，快速判断时间花在请求还是执行上。
3. 诊断面板。默认按事件序号或时间排序，可只看警告和错误；点击诊断会定位到对应原始事件。
4. 轮次时间线。每轮显示 TTFT、上下文占用/窗口、输入输出 token、重试、压缩和工具数量。失败或截断的轮次直接标红。
5. 工具行。显示命令预览、耗时、状态、输出大小、是否落盘和失败原因。
6. 原始事件表。保留序号、类型、级别、轮次、时间、耗时和完整 JSON；可按模型、工具、错误、FLAG、CTF、上下文过滤。

### 6.1 Skill、Goal 与稀疏投影的显示边界

- Skill 轨迹显示 `runs[].skills[]` 的 `total`、`covered`、`depth`、`depth_ratio`、`coverage` 和步骤证据，并可跳到对应的 `sequence`、`turn_id`、`call_id`。
- Goal 视图显示状态、阶段、代次、检查点、下一步动作、验收 rubric 和证据引用。工程师视图只显示当前封套的稀疏投影，不显示全局 Goal 或无关原始工具输出。
- 意图稀疏的原始事实来自 `IntentSlice`、`EngineerTaskEnvelope`、`ContextHandoff` 和事件账本。当前页面直接可见的字段以接口实际返回为准。`intent_coefficient` 与 `context_sparsity_ratio` 在没有统一事件字段或前端投影前必须显示为“实验性/未接入”，不能由前端根据字符数自行猜测。

诊断点击的导航顺序为：诊断 → 对应运行 → 对应原始事件 → JSON 详情。工具调用诊断还会尝试展开对应工具行。

## 7. 账本设计约束

- 单一事件账本，避免指标、日志、UI 各自维护时间线。
- 事件在产生位置携带足够上下文，读取端不补猜。
- 固定事件词汇，新增探针必须复用既有语义或明确扩展。
- 在捕获位置限制大小，避免敏感内容和超长输出污染账本。
- 投影负责诊断与聚合，前端只负责展示和导航。
- 保留原始事件入口，任何聚合结论都能回溯到证据。

当前实现不包含以下机制：

- 不引入独立追踪后端或采样器。
- 不设置前端自定义规则引擎。
- 不把严重级别写回事件账本。
- 不用估算值填充缺失的 token 或耗时。

## 8. 新增探针

新增探针时依次确认：

1. 现有事件是否已能表达该事实。能用既有字段表达时不新增事件。
2. 生产者是否唯一。一个事实只在一个位置写入。
3. 载荷是否 JSON 安全、有界、无凭据、无完整样本内容。
4. 是否需要在 `session_trajectory` 中建立消费者。没有消费者的字段不进入前端。
5. 是否需要诊断规则。诊断只描述记录，不控制运行。
6. 是否影响旧会话读取。新增字段必须有默认值或空值分支。

测试位置：

- `harness/verification/tests/test_observability_probes.py`：载荷边界、运行时发射。
- `harness/verification/tests/test_local_chat_probes.py`：CTF 动作、守卫观察、上下文压缩。
- `harness/verification/tests/test_local_chat_trace_diagnostics.py`：诊断规则与指标回退。
- `harness/verification/tests/test_local_chat_page_diagnostics.py`：页面结构、七列表格、脚本语法。

## 9. 轨迹流（Router / Worker）

`harness/src/oi_core/observability/trace_stream.py` 把两类账本归一化成同一个信封：`seq / time / type / turn / step / lane / summary / data`。

- Worker：`work_dir/runtime.sqlite3` 的 `events` 表，按 session 内 `sequence` 排序。
- Router：题板 `events` 表，按全局 `seq` 排序。

接口：

- `GET /api/router/trace?after=&limit=` 返回 Router 事件与语义行。
- `GET /api/router/worker/trace?worker_id=&after=&limit=` 返回指定 Worker 的运行时事件与语义行。
- `after=0` 返回尾部一页，之后用 `cursor` 正向追加；`has_older` 表示还有更早前缀未加载。

语义行（`rows`）把 `model_started/model_completed` 与 `tool_started/tool_completed` 各折叠成一行；完成事件到达前 `timeSeconds` 保持 `null`，不虚构耗时。CTF Mode 面板支持 Router/Worker 切换、语义/原始切换、三轨时间条和 JSON 详情；点击 Worker 卡片会直接打开该 Worker 的轨迹。

测试：`harness/verification/tests/atoms/test_trace_stream.py`（投影与分页）、`harness/verification/tests/test_local_chat_ctf_trace.py`（前端合并与渲染）、`harness/verification/tests/test_local_chat_web.py`（HTTP 契约）。
