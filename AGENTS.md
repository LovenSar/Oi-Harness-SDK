# Oi-CTF-Harness 工程约定

统一的执行内核加领域适配器。内核只实现与领域无关的运行时；领域通过适配器接入，不改内核。

## 一、分层

- **`oi_core/`**：唯一执行内核。轮次循环、模型与工具契约、上下文压缩、权限、存储、事件账本。
- **`adapters/`**：领域适配器。`adapters/ctf/` 存放 CTF 的判题、探针与能力装配；平台提交等运行时特质不在其中（见下）。
- **`agent_runtime/`**：兼容层，只做 re-export。新实现不得写入该目录。
- **`brain/aovs/`**、`tools/`：其他入口与实验工作台，同样只能通过内核契约接入。

三条硬性规则：

1. `oi_core/` 禁止 import `adapters`、`agent_runtime`、`brain`、`domains`。
2. 领域通过两个门进入内核，内核不 import 领域：
   - `DomainAdapter`（`oi_core/contracts.py:646`）：构建一次运行、解释结果。
   - `DomainCapabilities`（`oi_core/capabilities.py:46`）：内核准备请求时询问的领域问题——账本权重、笔记摘要、世界状态简报、高价值 token、跨压缩保留值。
3. 判据：删掉某个领域的全部内容后，内核仍应完整可用。做不到，说明这段逻辑放错了层。

新增领域 = 新增一个 adapter 包。只有对所有领域都成立的需求才改内核。

### 槽位判据

满足任一条才留注入点：测试里需要替换它；已有两个以上真实实现；消融实验要靠换掉它才能测出差异。只是「以后可能换」不算，否则内核变框架。

语义内核不留槽：事务边界、落盘顺序、决策唯一性、副作用判定。这几样一旦可替换，内核就保证不了崩溃可恢复、账目对得上。

单值注入与注册表分开：决策类只允许一个实现说话，走构造参数注入；工具、钩子、格式化器才用注册表。

### 领域逻辑与平台特质的边界

- **领域相关的，只做领域相关的**：CTF 的 flag 形状、占位值识别、探针、判题纪律属于领域，放进 `adapters/ctf/`，允许固化。
- **平台特质不得固化在代码里**：具体平台的提交端点、请求体字段、回执语义（correct/status/429/attempts_remaining）、题目问答结构（question_id/choices/multi_select）、平台实例接口都属于运行时契约。每个平台都不一样，不可能穷举兼容；底座和 adapter 都不得替平台推理。
- 正确做法：把平台文档路径与凭据环境变量交给模型，让它用 bash(curl) 自行调用平台接口，按真实 HTTP 状态与响应体自适应。代码只做与平台无关的最小校验（非空、占位值）。
- 判据：换一个新平台，不改任何代码就能跑。做不到，说明有平台特质被固化了，删掉。
- Router 只保留容器生命周期（list/start/close）与编排；提交与评分回执一律交还模型，题目完成态从平台列表同步，不由本地提交回执推断。

## 二、改动前先读

按顺序读到能回答当前问题为止，不做全目录扫描。

1. `oi_core/__init__.py` —— 内核公开面，即对外契约清单。
2. `oi_core/contracts.py` —— 数据结构、`DomainAdapter`、`RetainedValuePolicy`。
3. `oi_core/capabilities.py` —— 内核会向领域问什么、如何容错。
4. 按改动类型选读其一：
   - 轮次、停止、预算：`oi_core/engine/loop.py`
   - 上下文压缩与上下文窗口：`oi_core/context/_core.py`、`oi_core/engine/context_prep.py`
   - 工具注册与校验：`oi_core/tools/_core.py`（`TOOL_SPECS` 是唯一注册表）
   - 权限与审批：`oi_core/policy/`
   - 持久化与恢复：`oi_core/storage/`
5. 领域侧再看 `adapters/ctf/__init__.py`（能力装配）与 `agent_runtime/domains/ctf_run_adapter.py`（CTF 运行适配）。

## 三、不重复造轮子

1. 写新能力前，先在内核搜索是否已有实现；工具先查 `TOOL_SPECS`。
2. 能在现有接口上加参数解决的，不新开模块。
3. 不复制另一处实现再改。抽共用函数，或走能力门。
4. 外部有成熟实现或稳定规范时优先复用。
5. 同一行为只允许一份实现。发现两份相同实现，先合并再开发。

## 四、文件规模

- 普通源文件 200～500 行；400～600 行可接受，不为行数强拆。
- 单个函数尽量 50～80 行。
- 一个文件只有一个主要职责。
- 超过 500 行检查职责；超过 800 行按职责拆分；自动生成代码、大型常量、协议定义和高内聚状态机可以例外。
- 超过 1000 行仍保留单文件，须在下面的文件清单里写明原因。
- 文件规模不构成独立重构授权。

## 五、按功能自动提交

每完成一个可独立评审的功能、修复或契约，并通过该功能相关检查后立即 `git commit`，不得等会话结束集中补交。

1. 一次提交只包含一个功能。提交前检查暂存内容，禁止混入用户已有改动及无关文件。
2. 提交说明第一行使用东八区本地时间：`YYYY-MM-DD HH:mm 功能变更说明及原因`。
3. 禁止提交 `.env`、凭据、密钥、`logs/`、`_temp/`、敏感样本及临时产物。
4. 默认只做本地提交，未经明确授权不 `push`。
5. 禁止 `--no-verify`、强制推送、`git reset --hard`。
6. 无法安全隔离提交内容、检查失败或授权不明确时，停止提交并说明原因。

## 六、超长文件清单

超过 1000 行保留单文件的原因：

- `agent_runtime/domains/ctf_router/supervisor.py`（3,203 行）：Router 的 sync/fill/poll/decide/verify/handoff/reap、median 目标、Worker 重启上限、提交槽借用共享同一组 tick 顺序与内存状态，拆分会把单一状态机拆散。无状态 helper 已在 `supervisor_support.py`，进程存活恢复在 `watchdog.py`。
- `champion_agent.py`（1,797 行）：CTF 唯一运行入口与 CLI、adapter 装配、检查点恢复。模型、工具、提示词、结果、限额实现已迁入 `agent_runtime/`，本文件只剩装配与委托。
- `gateway.py`（1,390 行）：HTTP 路由、作业状态机、AOVS 事务收割、容器生命周期共同持有作业锁与运行目录边界。
- `agent_runtime/domains/ctf_run_adapter.py`（1,308 行）：CTF `TaskAdapter` 唯一实现，装配、恢复、执行器、工具分类、停滞检查点共享同一组状态。

## 七、运行时约定

- 会话启动读 `SOUL.md`、`IDENTITY.md` 与 `HEARTBEAT.md`。
- 收到心跳时按 `HEARTBEAT.md` 的清单处理；深夜和明显忙碌时保持安静。
