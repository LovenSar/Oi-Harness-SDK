# Oi-CTF-Harness 架构和边界

本文描述当前源码的分层、执行路径和信任边界。接口与字段以源码为准，不在本文重复展开。

## 分层

仓库源码位于 `harness/`，依赖方向只有一个：外层依赖内核，内核不依赖外层。

- **`harness/src/oi_core/`**：领域无关的执行内核。提供轮次循环（`engine/`）、模型与工具契约（`contracts.py`、`tools/`）、上下文压缩（`context/`）、权限策略（`policy/`）、持久化（`storage/`）、任务驱动（`task_driver.py`）、领域能力门（`capabilities.py`）、技能、记忆与验证器。
- **`harness/src/adapters/`**：领域与模型适配。`model/` 实现模型协议；`ctf/` 提供 CTF 求解入口 `champion_agent.py`、运行适配 `ctf_run_adapter.py`、提示词、探针、平台回执与 `ctf_router/`；`awd/`、`datacon/`、`harnessbench/`、`runtime/` 是其他领域或运行适配。
- **`harness/tools/`**：命令行入口 `cli.py`、Web 控制台 `web_chat/`、知识构建 `kb/`、离线验收 `offline_acceptance/`、部署与校验脚本。
- **`harness/knowledge/`**：知识数据、技能卡与知识引擎。
- **`harness/verification/`**：测试、基准、TLA+ / Alloy 规格与开发依赖。
- **`harness/examples/`**：最小适配器示例。

领域通过两个门进入内核：`TaskAdapter` 构建一次运行并解释每轮结果，`DomainCapabilities` 回答内核准备请求时的问题。内核禁止 import 领域模块，由 `harness/tools/arch_guard.py` 检查。

## 执行路径

**本地 Web 控制台与单次命令行**：`python main.py`（根目录入口，指向 `harness/tools/cli.py`）启动本机 Web 服务，默认监听 `127.0.0.1:8767`，工作区为 `_temp/web_chat`；直接传入提示词时以无头模式运行一次并打印回答。两条路径共用 `web_chat/server.py` 的会话与内核运行循环，模型协议由 `adapters/model/openai_chat.py` 提供，工具权限审批默认关闭（全部允许），可用 `--approval` 开启。

**CTF 求解**：`champion_agent.py` 在任务容器内创建 CTF `TaskAdapter`，交给 `oi_core` 的 `TaskDriver` 驱动运行，组装题目上下文、工具与知识库，写出 `result.json`、`blackboard.json`、`runtime_state.json` 与工件。根目录 `Dockerfile` 与 `compose.yaml` 只负责构建和定义这个工具镜像，不启动常驻服务。

**CTF Router**：`python -m adapters.ctf.ctf_router` 是控制平面进程。它持有平台令牌，负责同步题目列表、启动与关闭题目实例、按槽位调度 Worker 进程、维护 SQLite 看板，并在 `ctfy` 模式下提交候选答案与记录平台回执。Worker 由 `--command` 配置的进程命令启动，不接触平台凭据。

## 信任边界

- **内核与凭据**：执行内核不持有平台令牌。在 Router 受管 Worker 路径下，Router 是唯一向 Worker 分发题目与运行环境的控制平面进程，Worker 不继承平台令牌。本地控制台可通过 `local_chat_platform.py` 读取 `CTFY_TOKEN` 做平台探活，`local_harness.py --live` 也可在本地进程读取该令牌。
- **两条提交路径**：设置 `CTF_ROUTER_MANAGED_SUBMISSION=1` 时，Worker 通过 `record_answer` 上报候选，由 Router 统一提交并记录回执；未启用时，模型按平台文档用 `bash(curl)` 等方式自行调用平台接口，代码不代替模型提交。
- **平台适配**：`ctf_router/platform.py` 适配 benchmark 平台，Router 只列题、启停实例，不提交答案；`ctf_router/ctfy.py` 适配 ctfy.io 选手 API，Router 同时负责提交与回执解析；`platform_receipts.py` 归一化平台回执。通用模块不硬编码平台提交端点；`arch_guard.py` 禁止新增，现有存量按 `RATCHET` 豁免（`ctf_router/ctfy.py` 3 处、`tools/local_chat_platform.py` 1 处、`tools/local_harness.py` 2 处）。
- **证据归属**：模型输出与运行结束不等于解题成功。提交回执、答案记录与判题结果分开保存，结果汇总以平台确认的回执为准；模型生成的候选和工具观察标注来源，但不因此视为可信。
- **容器**：`lovensar-agent` 镜像以非 root 用户 `agent` 运行，工作目录 `/ctfy/work`，知识库与索引放在 `/app/knowledge/` 与 `/app/knowledge_local/`。

## 故障与恢复

- 本地会话、Router 看板与运行状态使用 SQLite 持久化；Router 周期巡检 Worker 进程与租约，回收失联 Worker 的槽位。
- 平台实例的启停与释放由 Router 记录，失败时保留记录供后续对账。
- 关键契约与状态模型的形式化规格位于 `harness/verification/specs/`，与源码的对应关系见该目录 README。

## 规模与取舍

当前设计面向单机：本机 Web 控制台、单进程 Router 加有限并发 Worker、本地 SQLite。多租户、分布式副本、高可用控制平面与美元硬封顶均未实现，也不是现有代码的承诺。
