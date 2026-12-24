# 智能体架构

本文说明当前源码中的执行架构、入口、内核契约和 CTF 提交链。通用运行时接口与实现细节见[通用运行时契约](AGENT_RUNTIME_HARNESS.md)，知识库组织见[知识架构](KNOWLEDGE_ARCHITECTURE.md)，Router 操作见[CTF Router 指南](CTF_ROUTER_GUIDE.md)。

## 分层与依赖方向

系统分为四层。上层调用下层，内核不反向导入领域模块。

| 层级 | 主要位置 | 职责 |
| --- | --- | --- |
| 入口与界面 | `main.py`、`harness/tools/cli.py`、`harness/tools/web_chat/`、`harness/tools/local_chat*.py` | 解析参数，管理会话和界面状态，向运行层提交输入 |
| 任务与领域适配 | `harness/src/adapters/ctf/`、`harness/src/adapters/awd/`、`datacon/`、`harnessbench/`、`programming.py` | 构造任务，装配工具和模型，解释运行结果并判定领域结果 |
| 执行内核 | `harness/src/oi_core/` | 轮次循环、模型与工具契约、上下文压缩、权限、预算、持久化、事件和任务调度 |
| 模型与存储接口 | `harness/src/adapters/model/`、`harness/src/oi_core/storage/` | 提供模型协议适配和 SQLite 持久化 |

内核通过两个门接收领域信息。运行级适配实现 `TaskAdapter`，由 `TaskDriver` 管理任务状态、代次、检查点、取消和恢复。请求准备阶段的内核查询由 `DomainCapabilities` 提供，包括账本权重、笔记摘要、世界状态简报、高价值 token 和跨压缩保留值。缺少能力时内核按空结果处理。

## 入口与运行装配

`main.py` 只转发到 `harness.tools.cli.main`。`cli.py` 在没有位置参数或传入文件路径时启动本地 Web 控制台，默认监听 `127.0.0.1:8767`，默认工作区为 `_temp/web_chat`。Web 控制台由 `harness/tools/web_chat/server.py` 提供 HTTP/SSE 路由，页面模板和脚本在 `web_chat/page.py`、`page_theme.py`、`page_traj.py`、`page_worker.py` 和 `page_md.py`。

`cli.py` 接收位置提示词时走无头路径。它为一次运行创建 `ChatSession`，默认连接 `http://127.0.0.1:3425/v1`，默认模型为 `opencode-go/deepseek-v4.1-flash`，默认工作区为 `_temp/cli_chat`。`ChatSession` 直接构造 `AgentRuntime`，把最终答复写到标准输出，把工具轨迹和 `[config]`、`[done]` 汇总写到标准错误。模型端点、模型、推理强度、上下文窗口、压缩预算和截止时间可由命令行参数覆盖。

本地会话核心位于 `harness/tools/local_chat.py` 及其 `local_chat_*.py` 子模块，当前没有独立的命令行入口，浏览会话通过 `main.py` 或 `harness.tools.cli` 启动 Web 控制台。`Chat` 与 `LocalChatTaskAdapter` 管理本地会话。存在运行时存储时，`LocalChatTaskAdapter` 将一次对话交给 `TaskDriver`，由 `TaskDriver` 调用 `AgentRuntime`。不存在存储时使用同一适配器直接构造并运行 `AgentRuntime`。`local_chat_router.py` 读取 Router 的 SQLite 看板和状态 JSON，不写入看板，并通过 watchdog 子进程启动和停止 Router。

CTF 运行由 `harness/src/adapters/ctf/champion_agent.py` 启动。Router 场景由 `harness/tools/ctf_worker_main.py` 在 Worker 工作目录中调用 `champion_agent.run_agent`。两条路径最终都进入 `TaskDriver`、`CTFRunAdapter` 和 `AgentRuntime`。

```mermaid
flowchart LR
  CLI["main.py / cli.py"] --> WEB["web_chat ChatSession"]
  CLI --> LOCAL["local_chat Chat"]
  WEB --> CORE["AgentRuntime"]
  LOCAL --> DRIVER["TaskDriver"]
  DRIVER --> CORE
  WORKER["ctf_worker_main.py"] --> CHAMPION["champion_agent.run_agent"]
  ROUTER["CTF Router"] --> WORKER
  CHAMPION --> DRIVER
  DRIVER --> CTFADAPTER["CTFRunAdapter"]
  CTFADAPTER --> CORE
  CORE --> MODEL["ModelAdapter"]
  CORE --> TOOLS["ToolExecutor"]
  CORE --> STORE["SQLiteRuntimeStore"]
```

## 内核契约

### 运行与结果

`oi_core.contracts` 定义入口和内核共享的数据结构。`SessionSpec` 描述会话身份和初始配置，`RunRequest` 描述一次运行的输入、操作和预算，`RunResult` 描述运行终态、用量和停止原因。`DomainOutcome` 单独表示领域验收结论，接受结论需要可信判定方和非空证据引用。`RunStatus` 表示运行生命周期状态，不能用模型文本或求解文本代替领域结论。

`RunRequest`、`RunResult`、`DomainOutcome`、`RunStatus`、`RetainedValuePolicy` 和 `RuntimeEvent` 由 `oi_core/__init__.py` 公开导出。内核版本号和 schema 版本由 `oi_core.versions` 管理。

### TaskAdapter 与 TaskDriver

`oi_core.task_driver` 定义 `TaskAdapter`、`TaskDriver` 和 `TurnDecision`。适配器声明 `session_id`、`task_id`、`request_id`，提供 `task_budget()`、`task_deadline()`、`build_runtime()`、`handle_result()` 和 `handle_skip()`。`on_cancelled()`、`on_stale_generation()` 与 `subtask_refs` 提供可选回调和子任务引用。

`TaskDriver(store, adapter, *, cancel_event=None, diagnostics=True)` 负责持久任务记录、代次所有权、检查点与恢复计划、取消、审批或对账等待、陈旧代次处理和诊断事件。`run(*, resume=False, allow_finished=False)` 返回任务 ID、代次、状态、检查点引用、原因和恢复计划。适配器返回 `TurnDecision` 决定停止、任务状态和原因。`build_runtime()` 返回的运行时未运行，驱动在一次工作单元中调用它；返回 `None` 时走 `handle_skip()`，用于只推进领域状态的轮次。

### AgentRuntime

`AgentRuntime` 位于 `oi_core/engine/`，公开入口在 `oi_core.engine`。它接收模型适配器、工具执行器、消息、工具规格、生命周期钩子、会话和任务标识、轮次与 token 预算、上下文窗口、压缩预算、取消事件、截止时间、存储账本、策略、工作区、领域能力和可选压缩器。默认工具规格是 `oi_core.tools.TOOL_SPECS`，默认并行工具上限是 10，默认自动压缩比例是 `DEFAULT_AUTO_COMPACT_RATIO`。

运行时每轮准备模型请求，记录 `model_started`、`model_completed` 等事件，校验并执行工具调用，记录 `tool_started`、`tool_completed` 或工具失败事件，再提交工具结果并继续循环。运行收尾写入 `run_finished`、`run_stopped` 或 `run_waiting_approval` 等事件。事件、消息、运行记录、工具调用、检查点和恢复状态由 `SQLiteRuntimeStore` 持久化。当前存储 schema 版本为 12，数据库使用 WAL 和 `synchronous=NORMAL`。

上下文压缩在 `oi_core/context` 和 `oi_core/engine/context_prep.py` 中实现。压缩分为确定性清理、模型自动压缩和窗口适配路径，领域高价值值和跨压缩保留策略经 `DomainCapabilities` 查询。工具输出超过配置阈值时由内核写入工件文件，消息中保留预览和路径。

### 工具、权限与账本

`oi_core.tools.TOOL_SPECS` 是内核工具注册表，定义 `bash`、`bash_batch`、`read_file`、`read_files`、`write_file`、`browser`、`oob`、`mcp` 和 `send_message`。工具规格包含输入契约、效果和只读或网络属性。`oi_core.policy` 提供策略决策和审批授权，`SQLiteRuntimeStore` 保存调用状态、结果和不确定副作用，用于恢复和对账。

## CTF 单任务路径

`champion_agent.py` 的工作目录由 `CTFY_WORK_DIR` 指定，默认 `/ctfy/work`。输入包括 `task.json`、`context_seed.json` 和附件，输出包括 `result.json`（`schema_version: 3`）和 `blackboard.json`。`read_task()` 优先读取当前运行上下文中的任务，其次读取工作目录的 `task.json`。`enrich_task()` 保留为直通接口，平台题目字段由模型按平台文档自行获取。

`run_agent(task, cancel_event=None, *, workspace_lease=None)` 管理浏览器状态、工作区租约和任务上下文，调用 `_run_agent` 进入当前内核路径。运行模式由 `CHAMPION_RUNTIME` 控制，唯一支持值为 `core`，也是默认值。启动后创建 `CTFRunAdapter` 和运行存储，由 `TaskDriver` 运行任务；同一任务已有未终止记录时使用恢复路径。

`build_ctf_run_adapter()` 完成 CTF 域装配。它读取种子数据、题目轮次限制和运行时限，加载 `blackboard.json`，构造 `RunLimits`、`DomainServices`、`CTFToolContext` 和工具注册表，再把运行级适配器交给 `TaskDriver`。CTF 工具在 `adapters/ctf/ctf_tools/registry.py` 中绑定，`kb_search` 和 `read_case_dossier` 使用知识检索，`submit_flag` 和 `record_answer` 绑定到 CTF 提交处理。依赖平台通道的 `send_message` 和 `fleet_status` 只在平台环境可用时注册。

CTF 适配器把每轮决策映射到 `TaskDriver` 契约。一次模型响应作为一个持久化事务边界。适配器处理上下文压缩、规划旁路、提交候选、试验记录、停止条件、结果汇总和黑板持久化。运行终态由 `RunResult` 和 CTF 结果执行器共同输出，`result.json` 中的字段不等同于平台回执。

## CTF Router 提交链

Router 入口是 `PYTHONPATH=harness/src python -m adapters.ctf.ctf_router`，支持 `--dry-run` 生成启动说明。Router 持有平台 token 和平台适配模块，负责题目列表同步、实例生命周期、Worker 槽位调度、看板维护和平台提交记录。默认数据库为当前目录的 `ctf_router.sqlite3`，可用 `CTF_ROUTER_DB` 覆盖。平台地址和 token 从 `BENCHMARK_BASE_URL`、`CTFY_PLATFORM_URL`、`BENCHMARK_TOKEN`、`CTFY_TOKEN` 等环境变量读取。

Router 为每个 Worker 创建工作目录并启动 `harness/tools/ctf_worker_main.py`。Worker 收到不含平台凭据和平台文档的环境，只接收题目文件、工作目录和运行参数。`ctf_worker_main.py` 读取 `task.json`，以及存在时的 `challenge.json` 和 `dossier.json`，调用 `champion_agent.run_agent`，并整理 `result.json`、`flags.json` 和 `evidence/<question_id>.txt`。Router 只读取这些结构化文件和平台状态，不解析 Worker 的控制台文本。

启用 `CTF_ROUTER_MANAGED_SUBMISSION=1` 时，Worker 只能通过 `record_answer` 记录候选答案及证据引用；`submit_flag` 在受管模式返回错误并要求改用 `record_answer`，在非受管模式同样拒绝 Worker 侧提交。`publish_worker_candidate()` 只把脱敏后的候选写入 Worker 的 `flags.json`，不直接接受候选。Router 的 `ctf_router/verifier.py` 校验题型、flag 形状、问题标识、证据引用和尝试次数，再交给 `ctf_router/submission.py` 的 `SubmissionCoordinator` 进行去重、提交、重试、恢复和对账。平台提交请求体和端点集中在 `ctf_router/ctfy.py`；`platform.py` 只负责题目列表与容器生命周期，不提交答案，`submission.py` 定义提交协议、去重和协调器。平台回执保存在 Router 数据库，Worker 不持有回执。

未启用 `CTF_ROUTER_MANAGED_SUBMISSION` 时，本地会话按平台文档使用可用工具调用平台接口。Router 仍可只读展示看板，但不在该路径中代替会话提交候选。`ctf_router/worker.py` 是 Worker 进程边界，`ctf_worker_main.py` 是 CTF Worker 的具体启动脚本。

## 知识库消费路径

知识引擎位于 `harness/knowledge/knowledge_engine/`。默认知识目录是 `harness/knowledge`，默认索引是 `harness/knowledge/index/knowledge.sqlite3`。`harness/tools/kb/kb_build.py` 默认把索引输出到 `knowledge_local/`，生成 `corpus/`、`manifest.json` 和 `index/knowledge.sqlite`。知识库构建和基准测试不是运行时的隐式步骤。

CTF 工具通过 `adapters/ctf/ctf_tools/knowledge.py` 解析知识路径。`CTFY_KB_DIR` 指定知识目录，未设置时优先使用存在的 `/app/knowledge`，否则使用仓库内 `harness/knowledge`。`CTFY_KB_INDEX` 指定索引路径，未设置时为知识目录下的 `knowledge.sqlite`。`CTFY_KB_ROOT` 指定知识根目录。`kb_search` 和 `read_case_dossier` 返回截断后的检索内容，默认上下文字符上限由 `KNOWLEDGE_CHARS` 控制。

## Web 与可观测性边界

Web 控制台的页签包括对话、轨迹、日志和状态。`web_chat/server.py` 暴露 `/api/state`、`/api/history`、`/api/trajectory`、`/api/process-view`、`/api/events` 和会话恢复接口。轨迹页读取运行账本、事件和检查点，展示单次运行的诊断与时间线。连接本机 Router 时，页面通过 `local_chat_router.py` 读取看板和 Worker 状态。界面展示不改变领域验收结果，领域结论仍以 `DomainOutcome`、CTF 工具证据和平台回执为准。
