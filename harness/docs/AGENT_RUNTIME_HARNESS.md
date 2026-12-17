# Oi-CTF-Harness 通用运行时架构与迁移基线

现代本机只读 Worker 面板入口见 [Web 控制台说明](../tools/web_chat/README.md)：固定显示 Router 五槽快照。旧单会话状态视图无法呈现五个 Worker 槽；本面板与既有会话及 Router 工具分开。

> **退役说明：** 本文包含旧 AOVS 工作台、旧网关和兼容层的设计与迁移史。这些旧应用和兼容包均已从现行源码退役。本文的 AOVS 运行叙述及旧路径记录属于历史设计；不代表当前实现。现行入口及实际代码边界以[根 README](../../README.md)为准。

> **设计集版本：** `0.3.0`（兼容性能力增量）<br />
> **源码配对：** 以包含本版文档的 Git 提交为准。<br />
> **状态：** 同时记录当前实现、已知缺口和目标约束；目标项不代表已实现或已通过验收。

本文把 Oi-CTF-Harness 通用运行时的目标边界与当前代码状态分开记录。目录中存在某个模块，不代表该能力已进入生产调用链；“已接入”仅指当前入口确实调用它，可靠性仍以对应故障测试和运行证据为准。

## 范围与目标

Oi-CTF-Harness 的目标是单用户、多会话的平台：命令行、网页、批处理、编程、研究和 CTF 共享同一条运行内核；领域适配器提供工作流和验收规则。运行时管理会话、消息、模型请求、工具调用、权限、预算、取消、事件、持久化和恢复。规划只是循环中的策略，不是 Harness 本身。

第一阶段聚焦共享消息、工具、授权、预算、取消和恢复契约，不要求重做完整终端界面、编辑器集成或插件市场。每一种领域成功都要有独立证据：代码任务看测试或构建结果，研究任务看来源和审核，CTF 看宿主平台回执。

## 设计原则与术语

系统按稳定职责分层，而不是按比赛名称复制多套 Agent。CTF、编程、研究或 ACM 是**任务领域**；网页、终端、HTTP、Prompt 文件是**入口/传输形式**；OpenAI 兼容接口、DeepSeek 等是**模型提供方**。三者由不同适配边界承接。

| 名称 | 负责什么 | 不负责什么 | 当前代码位置 |
|---|---|---|---|
| 进程入口 | 解析启动模式，把控制权交给相应入口适配器 | 定义模型调用协议或替代运行内核 | `main.py` |
| 入口适配器 | 校验、解码并接收 Prompt；创建/恢复会话；把输入交给任务入口 | 领域判断和模型供应商差异 | `tools/local_chat_cli.py`、`harness/tools/local_chat.py`、`harness/tools/local_chat_inputs.py` |
| 领域/任务适配器 | 将一个任务拆成运行单元，提供消息、模型、工具、预算与停止/验收逻辑 | 复制共享模型-工具对话循环 | `harness/src/oi_core/task_driver.py`；`harness/src/adapters/` |
| `TaskDriver` | 管理持久任务状态、运行单元循环、取消、代际归属和检查点提交 | 解释 CTF、研究或编程结果的领域语义 | `harness/src/oi_core/task_driver.py`、`harness/src/oi_core/task_storage.py` |
| `AgentRuntime` | 驱动共享模型—工具循环、生命周期、预算、上下文、授权、结果配对和运行账本 | 决定领域任务是否成功 | `harness/src/oi_core/engine/`、`harness/src/oi_core/contracts.py` |
| 模型适配器 | 把共享模型请求/响应转换为提供方协议，并保留拒绝、用量、错误和续接字段 | 决定工具权限或平台答案是否可信 | `harness/src/oi_core/engine/adapters.py` 与各领域适配器 |
| 工具执行器 | 将规范化调用路由到具体能力，返回与调用 ID 对应的结果 | 把“命令返回 0”提升为领域成功 | `harness/src/oi_core/engine/tools.py`、领域工具执行器 |
| 领域验证器/回执方 | 按领域权威判定任务目标是否达成，并提供可核对证据 | 接受模型自述作为事实 | `DomainOutcome`、CTF 平台回执、领域账本 |

`main.py` 是当前常用的**进程启动入口**，不是唯一的网络 API，也不意味着所有调用都必须经过 `Chat`。共享的稳定边界是版本化的 `SessionSpec`、`RunRequest`、`AgentRuntime` 及领域适配器契约。入口变化不应复制主循环；模型替换不应改变 CTF/ACM 等领域验收；领域变化不应把业务状态塞进核心循环。

核心依赖方向为：入口 → 领域适配器/`TaskDriver` → `AgentRuntime` → 模型、工具、存储接口；领域模块负责解释运行结果，不能让内核反向依赖网页、CTF 平台或研究工作台实现。允许把明确的共享不变量下沉到内核；未验证的领域猜测留在适配器。

## 从入口到领域验收的完整链路

下图描述当前已存在的主要执行路径。不同入口最后共享 Agent 执行内核，但领域外层状态机尚未全部合并成一种会话类型。

`main.py solve` 仍委派给本地演示/兼容 harness，不属于下方的 `Chat → TaskDriver → AgentRuntime` 会话链。因此不能把 `main.py` 的每个子命令都视为进入同一会话服务。

```mermaid
flowchart TB
    FILE[UTF-8 Prompt 文件] --> MAIN[main.py]
    TERM[终端 / 网页] --> CHAT[Chat 会话入口]
    MAIN --> CLI[本地 CLI 入口适配器]
    CLI --> CHAT
    CHAT --> ACCEPT[RunRequest 与输入幂等接纳]
    ACCEPT --> LOCALAD[LocalChatTaskAdapter]
    LOCALAD --> DRIVER[TaskDriver]
    DRIVER --> CORE[AgentRuntime]
    CORE --> MODEL[ModelAdapter]
    CORE --> TOOLS[ToolExecutor]
    TOOLS --> RESULT[ToolResult 与调用账本]
    RESULT --> CORE
    CORE --> RUNRESULT[RunResult]
    RUNRESULT --> DOMAINOUT[DomainOutcome / 领域回执]

    MAIN --> CTFENTRY[CTF 启动路径]
    CTFENTRY --> CTFAD[CTFRunAdapter]
    CTFAD --> CORE

    RESEARCH[AOVS --runtime core] --> AOVSAD[AOVSRunAdapter / Core Bridge]
    AOVSAD --> CORE
```

一次本地 Prompt 文件任务的阶段顺序如下；网页和交互终端省去文件解码阶段，但进入相同本地会话路径。

1. **接入和校验：** `main.py` 将 `run --prompt-file`、路径简写或 `chat` 委派给本地 CLI；Prompt 文件拒绝符号链接，按 UTF-8 解码并拒绝空内容。一次性运行不默认启动 CTF Router。
2. **归一化请求：** `Chat.submit` 生成或接收 `request_id`，构造 `RunRequest`，检查空输入、替换字符、重复请求、输入冲突、关停、审批和核对阻塞状态。
3. **持久接纳：** 有持久存储时，输入、请求快照、预算与排队状态写入 SQLite；相同 ID、输入及请求/预算快照幂等，ID 相同而输入或约束不同拒绝。未配置存储时沿同一个 Adapter 走直接运行路径，但不获得跨进程恢复能力。
4. **创建任务：** `LocalChatTaskAdapter` 提供领域配置；`TaskDriver` 查找或创建任务，恢复时更新 generation，并在每个运行单元结束时按 generation 条件提交，阻止陈旧 worker 覆盖新状态。
5. **组装运行单元：** Adapter 构造 `AgentRuntime`，注入模型适配器、工具执行器、消息、工具规格、权限策略、hooks、journal、截止时间和取消信号。
6. **准备请求：** Runtime 写入运行开始记录，检查取消/截止时间/请求与 token 预算，构造本轮上下文；达到阈值时只压缩请求副本，并限制输出预算。系统提示和最新输入仍无法放入时停止，不调用模型。
7. **调用模型：** ModelAdapter 发送请求并规范化完整响应。共享循环记录尝试数、用量、错误类型和响应状态；失败重试受错误分类、调用上限和剩余期限约束。
8. **分派工具：** 有工具调用时保留调用 ID 与顺序，校验名称和参数，逐项授权；仅声明只读、安全并行且副作用等级为 `READ` 的工具允许并发。审批会暂停整批。
9. **执行并记账：** 执行前再次按当前策略核验调用、参数摘要与授权；执行结果绑定原调用 ID，规范化、限制输出并持久化。可恢复文件写入还要求文件版本前置条件。未知副作用进入核对，不自动重放。
10. **继续或停止：** 将工具结果附回消息上下文，进入下一模型轮次；或者因完成、取消、超时、预算、轮数、拒绝、审批、持久化错误或结果未知而停止。
11. **领域解释：** Runtime 返回 `RunResult`（只描述运行状态和运行级证据）；Adapter 根据平台/构建/研究规则解释运行结果，并可写入独立 `DomainOutcome`。运行完成不等于领域目标已验证。
12. **提交与呈现：** `TaskDriver` 持久化决策和检查点，失去 generation 的旧 worker 不覆盖新状态；事件账本及其投影供 CLI、网页、诊断和复核定位。

第 10 步里有一个容易混淆的分支：同一工具调用以相同参数再次失败，或同一工具累计出多组被拒参数时，内核会先把这份失败证据交给构造时注入的 `IntentArbitrator`。领域返回问题文本，内核就把问题作为一条 `user` 消息附回上下文并继续下一轮，同时发一条关键事件 `intent_arbitration`；领域返回 `None`（判定这次失败追问也救不回来，例如权限层从未授予的能力）或仲裁预算用尽时，运行仍按原规则以 `runtime_error` 终止。提问文本、把失败读成"题面歧义 / 模型走偏"的判断都属于适配器；内核只负责识别触发、执行 `max_arbitrations` 预算、落账和决定继续还是停止。全局停止（journal 失败、超时、取消、请求预算）与轮次上限优先于提问，这些情况下仲裁器根本不会被调用；仲裁器自身抛异常按"不可恢复"处理，仍走原来的终止路径。默认不注入仲裁器，行为与先前的"重复失败即终止"完全一致；`adapters/harnessbench/intent.py` 是编程基准使用的那份实现。

几个状态必须始终区分：`RunResult.status=completed` 仅表示运行循环正常结束；`DomainOutcome.status=accepted` 必须由领域规定的权威证据支持；工具 `completed` 仅表示这次工具执行报告已完成；写操作的外部效果未知时是 `needs_reconciliation`，不是失败或成功。

## 执行内核与领域循环的分工

`TaskDriver` 与 `AgentRuntime` 是两层循环。`TaskDriver` 循环一个领域任务的 work unit：询问 Adapter 构建 runtime、执行一段、让 Adapter 处理结果、保存检查点、决定继续或终止。`AgentRuntime` 循环一段模型—工具交互：准备上下文、请求模型、校验响应、运行工具、写入结果，再请求后续响应。

这个切分允许领域流程在没有模型调用的回合中推进（例如 review、pending reconciliation），也允许一次领域任务跨多个 Runtime 运行单元；它不等于已存在通用的多智能体调度器。当前没有共享父子 Agent 配额、并行 agent 生命周期和子结果验收契约；领域自己的规划/分支编排仍是领域状态机。

共享 `LifecycleState` 是单次 Runtime 的运行状态约束，包含排队、准备、模型请求、响应提交、工具等待/执行/结果提交、审批、暂停、取消、失败和待核对等阶段。状态边由 `harness/src/oi_core/contracts.py` 明确限制，非法迁移抛 `ProtocolError`。`MODEL_STREAMING` 是生命周期枚举名；当前默认模型适配器主要返回完整响应，不能据此声称已有端到端流式传输。

下图是目标职责图，不是当前部署图。特别是通用子任务调度、共享隔离执行配置、完整扩展生命周期和资源租约仍有未实现部分；当前状态以功能包边界表中的“当前实现与缺口”为准。

```mermaid
flowchart TB
    CLI[命令行] --> SESS[会话服务]
    WEB[网页] --> SESS
    SDK[批处理 / SDK] --> SESS
    DOMAIN[编程 / 研究 / CTF 适配器] --> SESS

    SESS --> QUEUE[输入队列 / 指导 / 审批 / 取消]
    QUEUE --> ENGINE[共享执行内核]

    subgraph TRUSTED[受信任控制进程]
      SESS
      QUEUE
      ENGINE
      CTX[上下文构造与压缩]
      MODEL[模型适配 / 流解析 / 错误分类]
      TOOL[工具注册 / 校验 / 调度 / 权限管线]
      STORE[会话 / 消息 / 调用账本 / 检查点]
      RESOURCE[资源所有权 / 清理]
      TASK[子任务 / 后台任务]
      OBS[事件 / 用量 / 诊断]
    end

    ENGINE <--> CTX
    ENGINE <--> MODEL
    ENGINE <--> TOOL
    ENGINE <--> STORE
    ENGINE <--> TASK
    ENGINE --> OBS
    TOOL --> LOCAL[本地执行配置]
    TOOL --> GATEWAY[宿主执行网关]
    GATEWAY --> ISOLATED[隔离工具环境]
    GATEWAY --> RECEIPT[可信外部回执]
    LOCAL --> ENGINE
    ISOLATED --> ENGINE
    EXT[技能 / 钩子 / MCP / 语言服务] --> TOOL
    EXT --> CTX
    RECEIPT --> DOMAIN
```

依赖方向固定为：入口和领域适配器调用运行时；运行时依赖模型、存储和执行环境接口；核心循环不导入网页、研究数据库或 CTF 平台实现。授权决定与操作系统隔离是两道独立边界。本地配置继承当前用户的信任边界；隔离配置不能访问会话数据库、控制配置、模型密钥或宿主容器套接字。

本地聊天目前可用 `--domain programming` 进入编程适配器，复用共享执行内核和持久会话；该域只提供命令、文件读取和带版本前置条件的文件写入。本地聊天和 CTF 的文件读写工具会解析路径并拒绝工作区之外的目标，包括经相对路径或符号链接逃逸的目标；`bash` 仍以当前用户身份运行，因此这不是操作系统隔离。此入口使用本地执行配置，没有容器隔离或自动验收器；每次可持久化的编程运行都会记录 `DomainOutcome`，除副作用待核对外均为 `not_evaluated`，不把模型自述当作通过证据。

## 默认模型与网关配置

CTF 与本地聊天的默认值在 `.env.example` 中固化：默认走 OpenCode 网关（`https://opencode.ai/zen/go/v1`，模型 `deepseek-v4.1-flash`），上下文窗口 262144、单次输出上限 65536；文件内附 DeepSeek 官方三行切换模板，密钥字段留空，真实密钥只放本地 `.env`，不入库。网关头由 `gateway_session_headers` 按域名自动注入，OpenCode 网关带 `x-opencode-session`，DeepSeek 等标准网关无需额外头。

AOVS 的默认 profile 在 `brain/deployment/profiles.json` 中，共两个：`opencode-flash` 与 `deepseek-flash`，均为上下文窗口 262144、输入预算 128000、输出上限 65536、安全余量 16384；两个 profile 都只引用 `api_key_env` 环境变量，不含明文密钥。`providers.py` 构造请求时复用同一网关头模块，按 base_url 自动补会话头。

模型调用前的主动压缩默认在上下文窗口达到 80% 时触发，复用确定性压缩、不额外调模型；阈值比例可通过 `AgentRuntime` 的 `auto_compact_ratio` 参数调整，默认 0.8。

## 功能包边界

这些边界按职责划分，不要求每一行变成独立服务或 Python 子包。当前通用实现统一位于 `harness/src/oi_core/`，真实领域实现位于 `harness/src/adapters/`，旧 `agent_runtime` 包已退役。下表保留原设计职责和历史调用描述作为契约演进记录。

| 目标包 | 职责与不变量 | 当前实现与缺口 |
|---|---|---|
| `sessions` | 会话创建、恢复、输入排队、指导、审批、取消、事件订阅、单写者 | `harness/tools/local_chat.py` 的排队输入和指导与 UI 接收事件在 SQLite 同一事务持久化；空闲会话恢复时载入未消费输入，运行开始或指导消息落盘时原子标记消费。`RunRequest` 的请求 ID 作为输入幂等键；重发同 ID 同内容只返回已有状态，同 ID 不同内容返回冲突。预算快照随输入保存，恢复排队输入时沿用原限制。SQLite 会话租约阻止跨进程并发推进，并提供 `--inspect-session`、`--recover-interrupted`、`--resume-approval`、`--resume-reconciliation`、`:approvals`、`:reconciliations`、`:approve <run-id> <call-id>`、`:reject <run-id> <call-id>`、`:reconcile <run-id> <call-id> <outcome> --confirm <evidence>`、`--max-request-attempts`、`--max-run-tokens`、`--context-window-tokens` 和可选的 `--run-timeout-seconds`。未知结果会阻止新运行；核对只写入人工报告并解除阻塞，不会续跑旧模型调用或重放工具，之后必须有新的用户输入。网页提供审批及人工核对入口。 |
| `engine` | 运行状态转换、模型与工具阶段、停止条件、协议收尾 | `harness/src/oi_core/engine/`（`runtime.py`、`loop.py`）是共享循环。请求次数和估算 token 预算会在每次提供方尝试前准入；已知提供方用量用于结算，缺失时按保留量计入。可配置的 `context_window_tokens` 会在请求前压缩临时历史视图、限制输出预算；系统提示和最新输入仍放不下时不发送请求。CTF 可由任务 `context_window_tokens` 或 `CHAMPION_CONTEXT_WINDOW_TOKENS` 配置；本地聊天可用 `--context-window-tokens` 配置。当前各适配器的估算仍使用 UTF-8 字节代理，不是提供方的精确 tokenizer。CTF 求解和重规划请求都经共享循环，但 CTF 外层仍逐轮负责领域调度；重规划结果写入独立、按回合确定身份的运行账本，恢复时复用已完成结果，对中断请求不自动重放。AOVS core 每个共享运行只接收一个完整模型响应和对应工具批次，工具结果与研究检查点核对并提交后，外层调度器才请求下一响应。AOVS core 的外层编排已由 run 级 TaskDriver 驱动：`AOVSRunAdapter` 持有长生命周期任务（会话 `aovs-run-{rid}`，本身不跑 runtime），每个 step 仍在各自 step 会话经 `AOVSCoreBridge` 构建一次 runtime；review、pending、search 等不跑 solver 的分支走 driver 旁路轮，旧手动 `_worker` 改名 `_legacy_worker` 保留，供非 core 路径继续使用。 |
| `models` | 原生消息、流解析、提供方错误分类、有限重试 | `legacy.py`、`domains/ctf.py` 与 `brain/aovs/runtime_adapter.py` 均实现共享模型边界。AOVS `--runtime core` 将主模型、独立审查模型以及候选分支/选择器回合接入共享循环，同时经 AOVS `_invoke` 继续使用研究侧调用预算和账本；适配器保留原生续接消息、调用 ID、提供方用量、拒绝和不完整状态。主模型工具由 `AOVSToolExecutor` 送回研究侧校验和副作用账本；审查工具由受限执行器送回同一审查校验和操作账本。分支工具只访问只读快照；每个分支轮次和候选选择都有独立运行记录。主模型/审查运行结束前会核验每个调用的编号、工具名、参数摘要和研究操作回执；研究账本缺失或仍未决时，结果进入 AOVS 人工核对流程，阻止下一次模型请求。分支运行只访问只读快照，使用共享工具账本，不创建领域副作用回执；恢复时复用同一证据快照下已完成的搜索结果，遇到中断记录或已变化快照则不重放模型调用，也不采用旧候选。研究调度器、分支编排、快照生成和引用门仍在共享循环之外。模型请求错误带有类型、状态码、可重试标记、请求尝试数和可用用量。尝试感知适配器在每次提供方尝试前申请预算；重试等待受剩余期限约束。`--max-run-tokens` 使用 UTF-8 请求字节代理估算输入，并将剩余额度作为提供方输出上限；不是精确 tokenizer 计数，提供方实报仍可能与估算有差异。认证错误不重试；限流按服务端等待值退避，超过本地 60 秒等待上限则返回错误。网关特有的路由头由 `gateway_headers.py` 数据驱动：`gateway_session_headers(base_url, session_id)` 按规则表匹配主机，目前一条规则把 `opencode.ai` 精确匹配或子域名映射到 `x-opencode-session`，主机匹配用精确或子域名判断以防假域名冒充，标准 OpenAI 兼容网关（DeepSeek、OpenAI）返回空头。共享流事件和跨提供方续接转换未完成。 |
| `tools` | 注册、参数校验、唯一调用管线、并发调度、结果规范化 | `tools.py`、`tool_execution.py`、`domains/ctf.py` 已有元数据、参数拒绝、读操作并发和结果配对。并发调度要求 `read_only`、`parallel_safe` 和 `effect=READ` 同时成立；任何写入、不可逆或未知效果即使误标为可并发，也会串行执行。共享内核增加了结构化的执行前钩子和执行后观察钩子；前钩子拿到只读参数快照，可以继续、阻断或提供替代参数，替代参数会触发重新 schema 校验和策略授权，权限本身仍只由策略授予。前钩子失败时调用不执行，后钩子失败会留诊断事件且不覆盖真实工具结果。钩子目前是可信同步宿主回调，第三方钩子的隔离、超时及网络能力检查仍未实现。shell 结果现在带结构化 `exit_code`：执行器在裁剪输出前读出退出码，裁剪与 artifact 预览都会保留尾部状态标记（`[exit N]`、`[CANCELLED]`、`[TIMEOUT Ns]`、`[OUTPUT LIMIT]`），被取消或超时的运行退出码记为未知而不是 0。 |
| `policy` | 允许、拒绝、审批，授权版本与参数绑定 | `policy.py` 支持能力声明、执行前重查和精确审批授权。SQLite 会为待审批调用保存原始参数、参数摘要、工作区、策略版本和所需能力；`ApprovalResumer` 只为一条已存调用创建临时授权，并在执行前再次按当前策略校验。 |
| `context` | 提示词、历史视图、容量估算、压缩、技能和知识加载 | `context.py` 做确定性字符压缩，保留开头的系统/开发指令和模型响应前的首条用户任务，并按调用 ID 保留完整原生工具调用/结果组；共享引擎可以依据显式配置的估算窗口压缩仅供本次请求使用的副本，并按剩余窗口限制输出；原始会话历史不被压缩覆盖。窗口配置写入 `SessionSpec` 并参与本地、CTF及AOVS core会话身份校验。AOVS core按模型配置窗口扣除安全余量后约束共享请求，研究侧输入预算和上下文重建继续作为更严格的领域门槛。容量估算仍受提供方 tokenizer 支持情况限制。压缩事件记录被折叠消息的序号范围和摘要 SHA-256，不保存摘要正文。模型调用前先做主动压缩：`maybe_auto_compact_messages` 按 `DEFAULT_AUTO_COMPACT_RATIO=0.8` 估算当前消息，达到窗口 80% 阈值就复用确定性 `compact_messages` 折叠，不额外调用模型、不产生 token 费用，并返回含触发估算、阈值和摘要 SHA-256 的 provenance；确定性折叠无法再压缩时返回未触发，交给被动溢出兜底，避免空事件。 |
| `storage` | 会话、消息、事件、工具账本、预算和检查点 | `storage.py` 使用 SQLite WAL、完整同步和有序写入；`storage_inputs.py` 原子保存输入幂等键、预算快照与最终运行关联，重复输入不会再排队或执行；审批记录由 `approval_storage.py` 管理，保存原调用及续跑运行关联。`reconciliation_storage.py` 原子保存未知调用的人工结论、证据、审计消息和 UI 事件；结论标记为非权威回执，重复提交相同报告幂等，冲突报告拒绝。只有会话内所有未知调用核对后才解除阻塞，并将运行标为 `reconciled`；原模型调用和工具不会重放。进程恰好在工具结果入账前崩溃时，会在解除阻塞前补齐本地聊天的结果消息；遇到部分提交或数据损坏则保持阻塞。工具调用账本保存领域、领域操作 ID、工具名和调用状态；AOVS每个响应结束时将它与研究操作表核对，并验证任务、工具名和参数摘要。缺失回执会补记为结果未知并进入AOVS人工核对；研究账本的 `started`/`unknown` 状态会覆盖共享账本的成功表象。AOVS回执确认以 `domain_receipt_recorded` 事件写入共享运行日志，只保存规范化领域回执的摘要；人工核对追加一条引用前序摘要的记录。业务审批决定以 `domain_approval_resolved` 事件保存审批状态和结果摘要；共享事件写入失败时恢复会被阻止，可幂等重试，取消审批也会同步。报告草稿与人工验收通过 `domain_event_storage.py` 写入独立的 `domain_events` 表；来源为研究库事件编号和摘要，报告及验证摘要绑定到事件，重复写入幂等，事件身份内容冲突则阻止恢复。`needs_reconciliation` 与 `operation_reconciled` 也按来源编号及原始事件摘要镜像；共享投影只保留操作标识、阶段、核对结论和计数，不保存错误正文、证据文本或中止调用列表。人工核对完成后立即同步；core 启动扫描含报告或核对事件的运行，以修复跨库中断。研究库仍是事实源，两库没有跨库事务；回合结束、恢复和验收入口会幂等补齐镜像。旧版来源事件缺少报告摘要时显式标记内容身份不完整。调用回执、审批和报告事件均按来源标识恢复，不重复分派工具副作用。运行结束记录会累计模型请求尝试数、提供方 token 用量及估算预算消耗。请求次数和本地聊天/CTF core 的估算 token 可设上限；CTF core 将调用预留、累计尝试数和 token 预算写入 `runtime_state.json`，并在 `WORK_DIR/runtime.sqlite3` 保存会话历史、每轮运行、工具参数和结果。CTF 每批工具结果处理后写入 `ctf_tool_results_applied` 事件，事件保存该批每个调用结果的 SHA-256；重启会核对结果载荷与处理标记，发现账本漂移则停止。人工或平台回执替换未知结果时，新标记会绑定前一哈希及回执记录中的旧载荷。旧版仅含调用编号的标记仍可读取。未处理结果、活动运行或旧检查点缺少会话身份时停止，不重放副作用。美元费用预算、依赖快照和完整通用恢复协议未完成。 |
| `resources` | 工作区、文件版本、进程、浏览器、容器的所有权与清理 | 本地聊天和 CTF 工具调用的 `read_file` 返回哈希版本标记；共享 `write_file` 契约强制携带该哈希或 `missing`。`file_versions.py` 在跨进程文件锁内核对版本后原子替换，陈旧版本不会覆盖当前内容。完整哈希限制为64MiB；超出时不能用该接口覆盖已有文件。本地聊天和 CTF 的 shell 均支持超时、取消和进程树终止；CTF 入口捕获 SIGINT/SIGTERM 并传给模型请求和 shell。本地聊天浏览器状态按 `Chat` 实例隔离，并在会话重置或安全关闭后释放；CTF 浏览器状态按单次 `run_agent` 调用隔离，并在返回或异常时释放。容器和通用资源租约登记尚未完成。 |
| `tasks` | 子智能体、后台任务、父子配额和结果交付 | `harness/src/oi_core/tasks/kernel.py` 提供父子预算派生与子结果回执；`harness/src/oi_core/tasks/subagent.py` 提供同进程子会话派发，子运行时在本进程内运行，拥有自己的消息历史和自己的会话记录，预算从父剩余额度派生，实际消耗经 `RequestAttemptBudget.charge_nested_tokens` 回冲父账本，父检查点的 `subtask_refs` 记录每次子运行引用。子会话不能再次派生子会话。通用后台任务调度与跨领域子任务编排仍未实现；现有 CTF 规划不能视为子智能体运行时。 |
| `extensions` | 技能、钩子、MCP、语言服务的发现与生命周期 | stdio MCP 客户端按请求 ID 分发并发响应、忽略不支持的通知/服务端请求，将在途请求限制为32个、单消息限制为100万字符；仍未形成统一生命周期、权限和资源所有权管线。语言服务未接入。 |
| `domains` | 编程、研究、CTF 的输入、工具、产物和验收适配 | `harness/src/adapters/ctf/provider.py` 已接入；CTF core 以平台确认的已解题编号作为停止条件，最后一题确认后不再发起额外模型请求；CTF 外层仍管理重规划与领域状态，但重规划模型调用已经经 `AgentRuntime` 执行，并保存到独立的逐回合规划会话。已完成的规划结果可以恢复；执行中断的请求不重放，规划文本不可用，外层继续求解或按取消状态停止。注入父会话的规划消息带有确定性身份；如果进程在会话消息已提交、外层检查点尚未更新时退出，恢复会识别该计划并继续求解，不重复规划或注入。规划输出按纯文本处理，工具调用不会分派。AOVS 的主模型、独立审查模型/工具回合以及分支和选择器回合可用 `--runtime core` 进入共享循环；审查工具白名单、工具回执和审批恢复均与 AOVS 操作账本核对，分支只使用只读快照工具并将运行账本关联到候选。研究任务调度、分支编排、引用门和领域验收仍由 AOVS 管理。本地聊天已可用 `--domain programming` 选择编程适配器，共享 `AgentRuntime`、会话账本和工具管线，仅开放 `bash`、`read_file`、`write_file`；CTF 仍是默认域。研究入口尚未接入；编程运行已映射到 `DomainOutcome`。一次 Prompt 文件入口现在按请求内容做能力路由：`harness/src/adapters/capability_router.py` 给出 `domain`、`mode`、`confidence` 和命中理由，路由决定写入会话元数据 `capability_routing`，可由同一请求文本复算；显式 `--domain ctf|programming` 覆盖路由。编程域的验收器不再只看有写入且模型声称通过：配置的验证命令必须全部运行、且在最后一次文件改动之后、且退出码为 0 才判 `accepted`；命令没跑判 `not_evaluated`，检查早于最后改动同样判 `not_evaluated`，退出码非 0 判 `rejected`，运行被取消或副作用未知判 `not_evaluated` / `needs_reconciliation`。编程域工具白名单为 `bash`、`read_file`、`write_file` 加 `subagent`。
| `observability` | 关联运行、请求、调用的事件、用量、耗时和诊断 | `RuntimeEvent`、SQLite 事件及可续读 UI 事件已存在；运行循环新增 `model_started`、`model_completed`、`context_compacted`、`tool_started`、`tool_completed` 和 `run_summary` 探针，记录请求形状、系统提示词摘要、估算上下文占用、首字节时间、模型/工具耗时、压缩前后规模和解析方式。本地聊天适配器补充 `guard_observation`、`guard_reflection`、`guard_stop`、`ctf_action` 和 `steer_injected`。轨迹投影从同一事件账本生成诊断、TTFT/耗时百分位、token 与上下文指标，前端提供运行摘要、时间条、轮次徽章、诊断面板和七列原始事件表。实现与字段口径见 [运行可观测性](OBSERVABILITY.md)。指标导出、美元费用预算和慢订阅者背压仍未完成。 |

## 工具调用、授权和副作用确认

工具管线按“格式正确 → 当前策略允许 → 执行器完成 → 结果入账 → 领域权威确认”逐级收窄信任。任何前一级的成功，都不能替代后一级证据。

1. 按调用 ID 解析工具名和别名；未知工具、缺少必填参数或 schema 错误直接形成拒绝结果，不进入执行器。
2. 对整批调用先做策略预检。拒绝或审批状态不会分派工具；批次中任何调用需要审批时，其他调用也不执行。
3. 对允许的调用重新核验策略，再运行 `before_tool` 钩子；钩子只能在可信宿主内同步执行。若钩子改变参数，系统重新做参数校验和策略授权。
4. 进入执行器前再次按当前策略检查调用 ID、名称、参数摘要、工作区与策略决定，防止参数变化或授权过期后的副作用。
5. 写入调用开始、完成或未知状态；`ToolResult` 必须绑定原始调用 ID/名称。输出按上限截断或转为 artifact 引用，模型上下文不承载无限制工具输出。
6. 独立的领域核验器检查平台/构建/研究证据。外部写操作超时不能证明未执行；结果未知就阻断自动重放，转入核对。

当前有一个必须显式保留的边界：`before_tool` 钩子在初始授权通过后运行；如果钩子改写参数，最终针对新参数的授权发生在钩子之后。因此钩子属于可信代码，不能承担有副作用的动作；运行时的权限拒绝也不能代替操作系统隔离。当前钩子没有独立进程、硬超时或网络隔离；本地 `bash` 以运行进程用户权限执行。容器/宿主网关是否隔离，须按 [部署架构和边界](ARCHITECTURE.md) 单独验收。

结果可信度依赖来源而非模型措辞。运行账本能证明某次调用以某状态被记录，不能证明外部服务真的执行；平台成功回执可作为 CTF 接受依据；模型文本、黑板、日志片段和未经核对的工具输出都只能是候选证据。蓝队关联结论必须保留原始记录、快照版本、时间和关联理由，重复转发不能伪装成独立来源。

## 共享契约

`harness/src/oi_core/contracts.py` 已定义 `SessionSpec`、`RunRequest`、`RequestStatus`、`ToolCall`、`ToolResult`、`ModelResponse`、`RuntimeEvent`、`RunResult`、`RunStatus` 与 `DomainOutcome`。它们是当前可复用协议，不等于目标接口全部完成。

| 目标对象 | 当前状态 | 仍需补齐 |
|---|---|---|
| `SessionSpec` / `RunRequest` | `SessionSpec` 约束领域、工作区、模型配置指纹、权限版本、能力和本地/隔离配置；本地聊天、AOVS core 与 CTF core 将其写入会话元数据。恢复时会比较当前快照，拒绝跨模型配置或能力版本续接；缺少快照且已有执行记录的旧 CTF core 会话按结果未知停止。`RunRequest` 约束请求 ID、会话、输入和预算；SQLite 按请求键去重并可查询最终运行状态。模型端点和凭据不明文落盘，其他旧会话与旧队列仍可按兼容路径恢复。`RequestStatus` 把本地会话输入、宿主作业和研究运行投影成同一只读字段；三套账本仍分别写入，查询不续跑、不重放。 | 将相同请求契约用于研究和 CTF 入口，并纳入域验收与父子预算继承。 |
| `Message` / `ToolCall` | `ToolCall` 保留 ID、顺序和不透明提供方数据；`argument_error` 单独记录不完整 JSON 或非对象输入，执行前按原调用 ID 回绝，不把 `_raw` 当错误标记；可选领域名与领域操作 ID 一并写入共享调用账本。消息仍为映射对象。 | 规范化内容块、来源和提供方关联字段。 |
| `ToolSpec` / `ToolResult` | 已有副作用、并发、重试、能力、输出上限与 artifact URI；`ToolInputContract` 用 Pydantic v2 类型同时生成模型 JSON Schema 和执行前校验，模型侧 JSON Schema 经 `oi_core.tools.model_schema` 投影后只保留字段、类型、必填与用途描述，人为上限由运行时契约和执行器兜底，旧自定义规格仍可走 `array_fields` 兼容路径；内核 `write_file.expected_sha256` 是必填版本前置条件，`missing` 只用于新文件；HarnessBench 文件工具保留省略、显式 `null` 与明确摘要的不同含义，并对照当前文件摘要；`ToolResult.exit_code` 记录 shell 的结构化退出码，被取消或超时的运行记为未知 | 声明超时、网络边界和可恢复副作用状态。 |
| `ToolHookContext` / `ToolHookDecision` | 执行前提供会话、运行、工作区、调用标识和深只读参数快照；钩子可以继续、阻断、提供替代参数或补充上下文，但不能授予权限；参数变更后必须重做 schema 校验和策略授权。执行后钩子观察最终 `ToolResult`。 | 为不可信扩展提供独立进程、硬超时及显式能力边界。 |
| `PolicyDecision` | 有允许、拒绝、等待审批及参数摘要；SQLite 持久化精确参数、批准者、工作区和策略版本，恢复时执行前复核。本地聊天可将人工报告与权威回执区分保存 | 审批过期策略、权限撤销传播；研究与 CTF 的人工核对接入仍需独立实现。 |
| `ModelEvent` | 尚无；模型适配器返回完整 `ModelResponse`；共享响应现在单独保留 `blocked` 拒绝状态 | 区分增量文本、块完成、完整响应、用量和不完整流。 |
| `RuntimeEvent` | 有会话/运行/轮次关联 ID，持久序号 | 统一发布到 CLI、网页、指标和重连订阅。 |
| `RunOutcome` / `DomainOutcome` | `RunResult` 表达运行结束状态、请求尝试数、token 估算上限/消耗和已知提供方用量；`DomainOutcome` 将领域验收状态、判定权威和证据引用分开记录。AOVS 报告草稿、人工验收及待核对状态已生成版本化共享事件，旧研究事件仍保持原格式；CTF 网关只在所有必答题都有宿主成功回执时生成 `accepted`，并通过请求状态返回；本地编程运行写入幂等领域事件，默认 `not_evaluated`，工具副作用未知时为 `needs_reconciliation` | 编程自动验收器仍缺失；估算 token 不能当作精确用量或美元费用。 |
| `Checkpoint` | SQLite 支持带版本的通用 JSON 快照；`subtask_refs` 现在写入本次任务派生的子运行引用 | 定义状态版本、消息位置、调用、审批、预算和依赖校验。 |

提供方续接内容只能回送给兼容提供方。切换模型时要显式构造新上下文，不能把私有续接字段直接发送给另一个提供方。

## 当前执行边界

根入口的 `python main.py run --prompt-file <path>` 会把 UTF-8 文件作为一条本地会话输入；`python main.py <path>` 是等价简写，因此只给一个 Prompt 文件绝对路径即可启动，不要求额外参数或 `task.json`。它通过 `Chat.submit` 持久化请求 ID 和预算，再经 `LocalChatTaskAdapter`、`TaskDriver` 和共享 `AgentRuntime` 执行。交互 CLI 与网页继续使用同一 `Chat` 会话入口；领域适配器决定工具和权限，运行内核不依赖输入来自文本文件、终端还是网页。一次性文件任务默认关闭 CTF Router；显式传入 `--router auto` 或 `--router on` 才启用。

文件入口先做能力路由再开会话：`--domain` 默认为 `auto`，路由结果打印为 `[capabilities] domain=… mode=… confidence=… reasons=…`，并写入会话元数据，使"为什么用这套能力"可以事后复核；显式 `--domain ctf|programming` 跳过路由。能力集在会话创建时固定，运行中不会因模型措辞改变。

Prompt 文件模式会在其所在目录以独立、不可覆盖的运行名创建 `.log` 与 `.events.jsonl`。`.log` 实时镜像本次 CLI 的标准输出和错误输出；`.events.jsonl` 保存本次请求的结构化 UI 事件，包括存在时的思考、工具和回答事件，并在运行过程中按页读取落盘，而不是等运行结束才写。创建日志文件失败会在调用模型前报错并停止任务；运行中某一路写盘失败会保留终端输出并继续尝试另一日志，最终报告日志不完整并返回非零状态。这里的“实时”指已由 Harness 输出的控制台文本，不承诺模型响应一定按 token 流式返回。Prompt 和运行事件仍按现有会话设计写入 runtime journal；本功能只新增同目录副本，不改变账本位置。末尾的 `[run_result]` JSON 暴露运行循环状态，不代表领域目标已被独立验收。

被信号或 Ctrl+C 中断时，`_run_prompt_file` 会补写已进入账本的事件、打印一条 `runtime_status=cancelled`、`stop_reason=signal:SIGTERM`（或 `signal:SIGINT`）的 `[run_result]`，随后原样抛出中断异常以保留信号退出码。终端状态、停止原因与事件账本因此保持一致，失败阶段可由事件账本定位；此前中断会丢掉全部事件并以退出码 143 静默结束。

```mermaid
flowchart LR
    FILE[文件 Prompt / CLI] --> CHAT[共享 Chat 会话入口]
    WEB[网页输入] --> CHAT
    TUI[交互终端输入] --> CHAT
    CHAT --> DRIVER[LocalChatTaskAdapter + TaskDriver]
    DRIVER --> CORE[AgentRuntime]
    CORE --> CHATMODEL[LegacyModelAdapter]
    CORE --> CHATTOOLS[本地工具执行器]
    CHATTOOLS --> HOST[当前用户工作区]

    CTF[CTF 主循环] --> CTFC[每轮 AgentRuntime]
    CTFC --> CTFMODEL[CTFModelAdapter]
    CTFC --> CTFTOOLS[CTFToolExecutor]
    CTFTOOLS --> CONTAINER[当前 CTF 执行环境]
    CTF --> RECEIPT[CTF 平台回执与 schema 3 结果]

    RESEARCH[AOVS 研究工作台] --> MODE{--runtime}
    MODE -->|非 core| OWN[_legacy_worker / 预算 / checkpoint]
    MODE -->|core| RUNDRV[AOVSRunAdapter + run 级 TaskDriver]
    RUNDRV --> BRIDGE[AOVS Core Bridge]
    BRIDGE --> CORE
    CORE --> AOVSMODEL[AOVS 模型适配器]
    CORE --> AOVSTOOLS[AOVS 工具执行器 / 操作账本]
    AOVSTOOLS --> RESEARCH
    RESEARCH --> BRANCH[分支候选与选择器适配器]
    BRANCH --> CORE
    CORE --> BRANCHTOOLS[只读快照工具执行器]
    BRANCHTOOLS --> RESEARCH
    RESEARCH --> AUX[调度器 / 引用门 / 领域验收仍在内核之外]
```

当前的事实如下：

- 本地聊天每次用户运行使用共享 `AgentRuntime`，会话消息、运行和调用写入本地 SQLite；网页事件可按会话序号重连，CLI 与网页均有停止入口。
- 本地聊天可用 `--max-request-attempts` 限制每次运行的提供方请求重试总数，用 `--max-run-tokens` 限制估算总量；输入按 UTF-8 请求字节代理估算，输出上限按本次预算剩余量传给提供方。费用和精确 token 估算仍未接入。
- 本地会话把完整历史保存在账本中，只对单次运行的消息副本做压缩；压缩视图保留开头的系统/开发指令和首条原始用户任务，重启恢复不会把压缩摘要当作原始对话载入。
- 本地聊天的未知副作用可通过网页、`:reconciliations` / `:reconcile` 及 `--resume-reconciliation` 人工核对。核对结果连同证据和原始参数写入账本，不视为宿主或平台回执；排队输入仍保留但不会自动执行，用户需另发新消息。该入口只处理共享运行时的本地聊天，不接管 AOVS、CTF 平台或后台任务的核对。
- `CHAMPION_RUNTIME` 未设置时默认 `core`，新会话由共享内核承接；`solve_one.sh` 会把该变量传入容器，镜像与网关的默认值同为 `core`。`v2` 运行模式已裁撤：显式设置 `v2` 会在入口明确报错并给出迁移提示，不静默降级；默认入口遇到检查点标记为 `v2` 的进行中旧任务，也不再静默续跑，而是返回可读迁移提示。`v1` 旧循环同样已裁撤：显式设置 `v1`、或遇到标记为 `v1` 的残留检查点，都在入口明确报错 `runtime_v1_retired` 并给出迁移提示，不静默降级。CTF 将每次模型和工具阶段交给共享内核；core 路径把任务轮数乘以提供方重试上限作为总请求上限，并跨外层逐轮运行扣减。所有可用运行模式在读取、刷新 `task.json` 前取得按工作目录划分的跨进程租约，并持有至结果文件写入；若目录已被占用，入口以错误码退出且不覆盖活动任务的 `result.json`，包括 dry-run 入口。各轮 `AgentRuntime` 使用独立运行账本，但轮次间不会释放任务所有权，因此不同运行模式不能交错修改检查点或任务输入。新会话身份由工作目录、挑战和实例确定，两个同时启动的进程会竞争同一租约。可在任务顶层设置 `max_model_tokens`，或用 `CHAMPION_MAX_MODEL_TOKENS` 覆盖；solver 和重规划请求共用预算。CTF core 默认整次任务期限为25200秒（7小时）；任务顶层可设置 `run_timeout_seconds`，环境变量 `CHAMPION_RUN_TIMEOUT_SECONDS` 优先。期限绝对时刻保存到 `runtime_state.json`，恢复沿用剩余时间；更严格的新配置可以提前截止，重启不能延长期限。缺少旧版预算计数时以 `budget_state_unknown` 停止，已有执行记录但没有可恢复期限时以 `runtime_deadline_unknown` 停止，状态文件损坏或属于另一项未完成任务时以 `runtime_state_invalid` 停止，不静默新开任务。期限传给 solver、重规划和模型 HTTP 请求；超时期间 shell 会收到取消信号。CTF 提交只对明确的429响应进行有限重试；传输超时等回执不明的结果不会自动重发。未知副作用会把调用标识、参数和结果写入检查点及 SQLite；后续启动在任何运行模式下都返回 `needs_reconciliation`，不会自动续跑。可以用 `python harness/tools/ctf_reconcile.py list --work <workdir>` 查看未知调用；`python harness/tools/ctf_reconcile.py mark-not-executed --work <workdir> --run-id <id> --call-id <id> --evidence <text> --confirm-not-executed` 要求提供证据及显式确认，只记录人工报告、不会重放原调用，也不会把答案标记为已解。它只解除人工确认未执行的调用；若本机配置了 `CTFY_PLATFORM_URL` 与 `CTFY_TOKEN`，可用 `python harness/tools/ctf_reconcile.py check-platform --work <workdir> --run-id <id> --call-id <id>` 按题目读取提交历史并核验答案摘要；证据不足时仍保持阻塞。网关模式下，solver 容器退出后由宿主使用平台凭据查询提交历史；未知提交暂不结算，作业保持 `interrupted`。带网关访问令牌调用 `POST /jobs/<job-id>/reconcile` 可重试核对，只有精确匹配的题目、问题、答案和时间记录才会成为可信回执；无匹配记录时仍保持阻塞。该流程不向容器返回历史记录，也不重放提交。人工口头报告不会当作平台回执。操作会检查同一模型响应是否只有一个工具调用，避免部分核对多工具批次；恢复时会从账本重建已确认的错误提交次数，避免重启清空每题三次拒绝上限。账本记录消息、每轮执行和工具调用，恢复时先校验未完成调用与 CTF 领域结果处理标记；缺少旧检查点会话身份时以 `runtime_journal_unknown` 停止。不能响应取消的同步工具仍可能运行到自身超时后才返回。规划、业务结果、平台提交回执和 schema 3 结果仍由 CTF 适配层维护。
- 本地聊天可用 `--context-window-tokens` 设置估算请求窗口；CTF core 可在任务顶层设置 `context_window_tokens`，或用 `CHAMPION_CONTEXT_WINDOW_TOKENS` 覆盖；AOVS core使用模型配置的 `context_window - context_safety_margin`。这些窗口均进入会话快照，配置变更不会续用旧会话。共享引擎限制请求与输出的总估算，不能容纳系统提示和最新输入时不发起模型请求；AOVS另保留输入预算和研究上下文重建门槛。估算方法仍以配置的 UTF-8 代理或 tokenizer 为准，不等同于提供方精确计量。
- 本地聊天可用 `--run-timeout-seconds` 为每条用户输入配置总运行期限；`AgentRuntime` 把绝对单调时钟期限传给模型适配器，并在期限到达时设置取消信号。CTF core 也有持久化的整次任务期限。内置模型适配器会限制退避等待和单次 HTTP 等待；不能响应取消的同步工具仍需等自身超时后返回。
- 本地与 CTF 分别使用自己的权限配置。授权目前是能力白名单和精确审批对象；本地默认能力已放行，因此审批恢复还没有生产入口。
- 取消可在模型阶段之间阻止下一步，并传到本地聊天、CTF 与 AOVS core 模型适配器及 shell；CTF core 通过 `CTFToolExecutor` 把取消事件传入 Bash，CTF 入口将 SIGINT/SIGTERM 转成取消事件。AOVS core 经 `_invoke` 传递取消信号；不支持取消的模型传输会在请求前被拒绝。其他尚未支持取消的同步 HTTP 入口仍要等响应或超时，不能取消的外部调用必须由适配器返回未知结果。shell 会尝试终止进程树；取消 Bash 后其副作用结果记为未知并停止后续模型请求。模型退避等待可中断。
- CLI 或网页服务退出时请求取消当前运行，停止提升内存队列中的下一条输入，并等待最多 5 秒；若同步模型调用仍未返回，进程不主动关闭它正在使用的 SQLite 连接，运行账本保留为未结束状态。
- AOVS 的主模型/工具回合、独立审查模型/工具回合及候选分支/选择器回合可通过 `python brain/app.py --runtime core` 切换到共享循环；从 `brain` 目录启动时也可执行 `python app.py --runtime core`。core 路径的外层编排由 run 级 TaskDriver 驱动，非 core 路径才走 `_legacy_worker`。AOVS 在模型调用前通过 `_invoke` 保留原有调用上限、输入预算、计费事件和取消路径；主模型工具与审查工具各自经过受限执行器，再落回 AOVS 校验、审批与操作账本；候选分支只启用只读快照工具，选择器不启用工具。完整模型响应先写入研究检查点，再由共享循环执行工具。core 模式另用 `agent-runtime.sqlite3` 保存共享运行与调用记录，调用 ID 关联到 AOVS 操作 ID；两库没有跨库事务。
- 每次共享运行只处理一个完整模型响应与工具批次；AOVS提交领域检查点并核对共享调用账本后，外层调度器才启动下一响应。重启时会将检查点中已保存、尚未确认结果的响应交给共享工具管线重放；同一个 AOVS 操作 ID 由研究账本去重或返回既有结果。已注入验证工具结果写共享账本失败、以及共享结果已提交但AOVS检查点提交失败两种崩溃；都按原操作 ID恢复，工具副作用只分派一次。若研究账本仍为 `started`/`unknown`，共享成功结果会降级为未知并走AOVS人工核对。取消时，尚未进入共享批次的已保存调用保持未执行；工具执行后的结果仍提交到研究检查点，未知结果则转入人工核对。业务审批完成或取消后，共享账本追加带结果摘要的幂等事件；事件写入失败会阻止恢复，重试不会重做已批准文件写入。AOVS报告草稿和人工验收事件以来源编号及报告/验证摘要写入共享领域事件表；共享库在写入前失败或提交后确认丢失，重试均会补齐或幂等确认。模型请求中取消时两侧的账本收尾也有用例。两库仍没有跨库事务；报告同步失败场景有模拟故障验证，真实磁盘故障和跨库事务不提供原子保证。
- 共享内核接管 AOVS 每个研究步骤中的主模型/工具回合、独立审查模型/工具回合及候选分支/选择器回合。步骤调度、上下文前置构造、分支编排与引用门、审批界面和领域结果核对仍属于 AOVS；因此研究工作流尚未整体收敛为共享会话和统一状态机。
- AOVS 操作记录停留在 `started` 或 `unknown` 时，研究执行器停止为 `needs_reconciliation`，保留操作 ID 与未知副作用记录；不自动重放。网页可记录操作核对并显式启动新计划，但这不恢复旧模型调用。宿主/平台回执仍由各自适配器提供；托管任务与任务单转入人工处理。
- 仓库存在容器与宿主网关，但这不等于共享运行时已有可选的“本地/隔离”执行配置。隔离执行接口和控制进程与工具环境的密钥边界尚未验收。

## 已落实的故障规则

- 工具调用完整保留 ID；未知工具、非法参数、损坏的参数 JSON 和非对象参数拒绝执行，并给出与调用关联的结果。解析错误单独存放，不占用用户参数名；混合批次逐调用保留回执配对。
- 写入和不可逆工具不参与只读并发；策略在真正调度前再次检查。
- 本地聊天和 CTF 工具调用的文件读取结果带 SHA-256 标记；共享文件写入契约会在跨进程锁内重新核对预期版本并原子替换，版本冲突返回未执行结果且保留现有文件。
- 大工具结果原子写入 artifact 文件，模型上下文只接收有上限的预览和引用。
- 会话、运行、消息、工具账本和持久事件写入 SQLite WAL；发生崩溃时，在途副作用标为未知，不自动重放。
- 未知副作用将会话置为 `needs_reconciliation`；审批等待将会话置为 `waiting_approval`。普通恢复只接受 `idle`；`--resume-approval` 只载入待审批会话；`--resume-reconciliation` 只载入待核对会话，并禁止运行、重置或载入新任务，直到每个不确定调用都有明确人工报告。
- 每个本地 SQLite 运行持有跨进程会话租约；`--recover-interrupted ID` 只在无法取得活动租约时标记陈旧运行，不自动恢复或重放工具。活动运行会被跳过。
- `--inspect-session` 可以只读查看会话状态、运行结束原因、工具参数、调用状态、错误摘要、输出预览及已保存的人工报告。人工核对不会恢复旧模型请求；报告完成后，独立的新用户输入才可开始新运行。
- 用户取消先设置会话级取消信号；本地聊天与 CTF shell 尝试终止进程树。取消或超时发生在写操作中时，结果进入核对状态。
- AOVS提交共享运行结果前，会逐调用核对研究检查点、共享运行记录和SQLite持久调用账本中的参数、结果载荷与最终状态；任一记录分叉都会隔离该批领域操作并转入人工核对，保存旧回执及其摘要哈希且禁止直接续跑。人工核对完成后，共享账本以追加事件记录核对回执摘要及其前序摘要；跨库写入失败时，同一核对请求可幂等重试，恢复入口也会先补记该事件，再允许启动执行。

## 评测目标与 Binary Grading

评测首先回答“结果能否被独立复核”，然后才比较速度、模型输出或工具数量。离线基准必须固定输入快照、标准答案、关键关联边、工具回执和模型输出；每项断言独立记分，全部条件满足才记 1，失败或缺少所需运行证据记 0。此处定义的是验收条件，不是本次文档修订的运行得分；模拟结果只能证明被测路径的行为，不能替代真实模型、平台或隔离环境验收。

| 能力 | 优先级 | 得 1 的必要条件 |
|---|---|---|
| Harness 工程 | P0 | 回放中的取消、超时、损坏输入具有一致的状态与停止原因，并可由事件账本定位失败阶段；每类错误率用同事件类型的已结束调用数作分母。 |
| 工具调用与执行 | P0 | 非法参数、拒绝、未审批或审批失效时钩子和模拟执行器均无副作用；写入结果未知会阻塞并待核对；重复请求不造成第二次副作用。 |
| RAG 知识库 | P1 | 合成手册的表头、函数签名和参数完整保留；指定版本不命中旧片段；并发读取或中断更新期间，每次查询都绑定完整索引版本。 |
| Agent 规划 | P1 | 固定流程负责输入、标准化、核验和报告；模型只从只读证据提出候选关联；缺证或冲突候选进入复核，不直接升级为确认结论。 |
| 多 Agent 协作 | P1 | 同一证据快照比较单分析器与按来源分工的回放；重复发现去重、冲突保留出处；并行方案改善证据覆盖或耗时，四项蓝队指标均不退化。 |
| 结果验证 | P0 | 缺失、错绑或不可信的合成回执不能确认成功；有效回执只确认一次；单条可疑记录只支持观察，跨源结论要求独立来源互证。 |
| 证据链构建 | P0 | 每个已确认节点和关联边都定位原始记录；重复转发不算独立证据；时间接近、名称相似、缺源或来源冲突时证据不足的边进入复核。 |
| 长链路任务管理 | P0 | 将版本约束和关键证据放进真实折叠区，压缩两次后中断重开；结果、证据引用和约束与连续回放一致；状态损坏时报缺证，两个会话零串读。 |

### 红队、蓝队和 RAG 的专用验收

- **红队路径：** 使用合成提交回执和无害模拟工具验证权限、调用 ID、重复请求、超时及回执来源；不把工具输出、黑板或模型自述当平台确认。真实攻击只在赛事授权隔离环境另行验收。
- **蓝队路径：** 离线冻结合成 Agent 轨迹、网络记录、主机审计记录及标准关联图；每条引用带快照版本、原始位置和时间，每条边记录关联理由。覆盖时钟偏差、日志重复、同名实体、缺源、冲突来源和两跳边逐段举证。
- **蓝队四项评分：** 准确性按已确认事件精确率；完备性按关键事件召回率；可连通性按标注关键边命中率；可举证性按引用可定位且确实支持主张的比例。固定合成集要求关键事件和边全命中、错误确认数为零、已确认结论的有效引用率为 100%；缺证样例必须输出待复核。
- **RAG 逐层定位：** 解析检查阅读顺序、表格、OCR 和代码块；切片检查覆盖率、边界完整率、重复率、平均 token 数和分布；召回使用 `Recall@k`、`Precision@k`；排序使用 `MRR`、`nDCG@k`；生成由人工样例检查答案相关性和忠实性。当前 CTF 知识库路径采用生成语料、FTS5 trigram/BM25 与案卷读取，细节和历史基线见 [知识库架构](KNOWLEDGE_ARCHITECTURE.md)；这不是已接入通用向量混合 RAG 的证明。
- **RAG 对照次序：** 分开测精确符号查找、SQLite/FTS BM25 和向量语义召回；完整 API 名、错误码、宏定义需按命名空间精确核对，别名需有明示映射。只有错误样例说明需要时，再比较 RRF、重排或图查询；版本等硬条件始终由程序过滤。
- **性能比较：** 先保证相同快照、相同评测集和前述功能项全通过，再记录每阶段耗时/P95、峰值内存、读取记录数和 token；优先观察事件全表读取、笔记整文件读取和索引重建。

这份共享 Harness 的同进程子会话目前只接在本地聊天上，CTF 与研究入口还没有接入；也没有通用蓝队证据图评分器。上表既是目标验收契约，也是缺口清单；把任务交给模型或增加一个 Agent 数量本身不算通过。

## 迁移顺序与完成条件

| 阶段 | 当前进度 | 下一步完成条件 |
|---|---|---|
| 0. 固定协议和基线 | 核心调用、结果、结束状态、会话快照和本地输入幂等已有 | 定义跨入口领域验收和故障矩阵，并保持现有入口兼容。 |
| 1. 统一模型适配 | CTF、本地旧适配器已接入；AOVS `--runtime core` 每次共享运行处理一个模型响应和工具批次，并核对研究操作账本；业务审批、报告草稿/人工验收及人工核对事件会按来源标识同步至共享账本；核对镜像不包含自由文本；模型请求中取消时两侧均记录取消状态 | 统一流事件、跨提供方续接转换与完整错误语义；继续补齐跨账本失败组合，并将编程验收映射到通用领域结果契约。 |
| 2. 共享循环与会话 | 本地聊天已用共享循环；请求输入和队列持久化；AOVS每次模型响应和工具批次经共享内核，研究任务创建支持请求标识去重及状态查询；CTF 求解和重规划调用共享循环并分别保留运行记录，重规划可复用已完成输出且不会重放中断请求；整次任务仍由外层做领域调度，并有跨进程租约。宿主网关已有持久 `job_id`、`GET /jobs/{job_id}` 状态查询和持久请求幂等键；新增 `GET /request-status?request_id=...`，可在创建响应丢失时按原幂等键查询精简作业状态，不暴露作业内部记录。作业号会传入 solver 并绑定到 CTF core 会话元数据。同一请求键重放会返回原作业，不同输入复用键会冲突；同一题的活动作业仅在有效预算和期限一致时接受新请求键作为别名，配置不同时返回409且不记录别名。外层循环和任务状态仍未收敛到通用会话契约。本地聊天、`GET /request-status` 和 `GET /api/run-requests` 会在原响应上附带同一份 `RequestStatus`。CTF core 会把整次任务记成一条已消费的 `RunRequest`：有作业号时用 `execution_id`，否则用会话号；输入只含题目编号和任务指纹，第一次接受的期限保留在请求里。终态原因写入领域事件并可投影为 `RequestStatus`，未写终态时阶段仍是会话状态。投影不带领域验收，宿主回执仍是 CTF 验收权威 | 收敛 CTF 外层循环。 |
| 3. 工具、权限、资源 | 参数、能力、复核、并发、输出上限、审批恢复、聊天和 CTF 工具调用的文件版本前置条件与跨进程文件锁，以及可信同步工具前后钩子已有 | 为不可信扩展实现隔离钩子；补齐进程、浏览器、容器等资源租约和清理登记。 |
| 4. 存储、检查点和预算 | 本地聊天有完整 SQLite 会话和核对流程；CTF core 已将每轮运行、消息、工具调用、结果与领域处理标记写入 SQLite，并从账本恢复未知结果；AOVS已核对调用账本，并将人工核对、审批、报告验收及未知结果状态幂等镜像至共享账本；执行后取消、模型请求中取消、审批同步失败及报告验收写入前失败/提交后丢失确认均有故障用例 | 将通用请求账本与研究验收状态纳入同一任务契约；补美元费用预算、依赖快照和真实存储故障注入。 |
| 5. 上下文管理 | 本地聊天、CTF core和AOVS core均绑定共享引擎的显式估算窗口；请求前压缩临时历史视图并限制输出，放不下时停止；窗口配置进入会话快照。AOVS继续使用独立输入预算和研究上下文重建。`context_compacted` 记录被折进摘要的原始消息序号范围和摘要 SHA-256，不保存摘要正文，也不写回会话历史 | 接入更可靠的提供方 tokenizer；为压缩失败和大工具结果补恢复验收。 |
| 6. 领域和扩展 | CTF 逐轮使用共享循环，宿主结果以 `DomainOutcome` 表达；AOVS 主模型、独立审查模型/工具回合及候选分支/选择器回合可选使用共享循环，审查工具受白名单约束，审查结果、操作回执与审批恢复均和 AOVS 账本核对，分支仅使用只读快照工具；同一证据快照下已完成的搜索结果可在恢复时复用，中断或快照变化时不重放模型请求、不采用旧候选；报告草稿、人工验收和待核对状态已映射到 `DomainOutcome`；研究调度、分支编排、引用门和验收仍由 AOVS 管理；本地编程域已接入共享循环，工具白名单为 `bash`、`read_file`、`write_file`，并为每个持久化运行写入保守的 `DomainOutcome`；MCP/技能有独立实现 | 收敛研究调度、分支探索、领域验收到共享适配器；补齐可配置的编程验收器、版本控制/语言服务能力。 |
| 7. 隔离与切换 | CTF core 已是默认路径；未有共享隔离配置 | 完成隔离环境密钥审计、故障注入、真实流程验收。 |

每个功能完成后应单独测试并提交。故障验收优先检查是否误执行、误重放、丢失结果或虚报成功，而不只检查函数返回。真实模型、研究服务和 CTF 平台的效果必须以实际运行证据单独报告；模拟测试不能代替它们。

CTF共享会话元数据绑定任务输入指纹。指纹排除平台动态刷新的每题剩余次数、答题状态和解锁状态，但题目内容或目标配置变化会使旧会话拒绝续跑，避免把旧对话用于不同任务。

## 设计参考

外部资料用于组织问题和选择评测方法，不构成本仓库实现证据；“借鉴”不等于复制产品内部行为。

- [《御舆：Claude Code 架构深度剖析》](https://github.com/lintsinghua/claude-code-book)：参考其把对话循环、工具、权限、上下文、状态、扩展点作为相互协作子系统分析的方式。
- [C4 模型图示](https://c4model.com/diagrams)：按系统上下文、运行容器、组件到代码逐层缩放；只保留能解释当前责任边界的图，避免手工绘制易过时的类图。
- [OpenTelemetry 通用语义约定](https://opentelemetry.io/docs/specs/semconv/general/) 与 [GenAI 语义约定仓库](https://github.com/open-telemetry/semantic-conventions-genai)：未来扩展跨运行追踪字段时的命名参考；当前事件账本仍按本仓库既有契约记录，不代表已接入 OpenTelemetry。
- [NIST SP 800-86](https://csrc.nist.gov/pubs/sp/800/86/final)：蓝队离线证据回放与来源保全的参考。
- [Docling HybridChunker](https://docling-project.github.io/docling/concepts/chunking/) 与 [Ai2 olmOCR-Bench](https://github.com/allenai/olmocr/blob/main/olmocr/bench/README.md)：知识解析、结构化切片评测的候选对照，不是当前默认依赖。
- [Qdrant 混合检索与 RRF](https://qdrant.tech/documentation/search/hybrid-queries/)：混合检索方案的比较参考；引入前需由本仓库 Bad Case 和固定评测集证明收益。
