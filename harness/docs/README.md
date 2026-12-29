# 文档索引

本目录是设计、运行时、路由、知识库、运维与验证文档的索引。仓库使用入口见根目录 [README.md](../../README.md)，工程约定见 [AGENTS.md](../../AGENTS.md)，本目录的文档传播规则见 [AGENTS.md](AGENTS.md)。

## 总体与入口

- [`AGENT_OVERVIEW.md`](AGENT_OVERVIEW.md)：项目用途、源码结构与开发验证入口。
- [`ARCHITECTURE.md`](ARCHITECTURE.md)：当前分层、执行路径与信任边界。
- [`OPERATIONS.md`](OPERATIONS.md)：本机 Web 控制台、单次命令行、CTF Router 与镜像构建的操作方式。
- [`DEPENDENCIES.md`](DEPENDENCIES.md)：第三方资源、镜像依赖与交付校验。

## 运行时与验证

- [`AGENT_RUNTIME_HARNESS.md`](AGENT_RUNTIME_HARNESS.md)：通用运行时的契约与设计边界。
- [`AGENT_ARCHITECTURE.md`](AGENT_ARCHITECTURE.md)：`champion_agent.py` 的运行架构与单题工作流程。
- [`AGENT_BASELINE.md`](AGENT_BASELINE.md)：固定回归集与实测基线。
- [`VERIFICATION_RUBRIC.md`](VERIFICATION_RUBRIC.md)：验收标准与证据要求。
- [`RELEASE_ACCEPTANCE.md`](RELEASE_ACCEPTANCE.md)：发布验收项。
- [`development/COMPONENTS.md`](development/COMPONENTS.md)：组件级说明。
- [`figures/agent-runtime-harness.md`](figures/agent-runtime-harness.md)：运行时结构图。

## CTF 路由

- [`CTF_ROUTER_GUIDE.md`](CTF_ROUTER_GUIDE.md)：Router 运行方式、平台模式与看板。
- [`CTF_ROUTER_IMPLEMENTATION.md`](CTF_ROUTER_IMPLEMENTATION.md)：Router 与 Worker 的实现契约。
- [`离线CTF智能体工具清单.md`](离线CTF智能体工具清单.md)：离线环境工具盘点。

## 知识库与观测

- [`KNOWLEDGE_ARCHITECTURE.md`](KNOWLEDGE_ARCHITECTURE.md)：知识库的组织方式与消费路径。
- [`KNOWLEDGE_LOCAL.md`](KNOWLEDGE_LOCAL.md)：本地知识构建的来源与分类。
- [`OBSERVABILITY.md`](OBSERVABILITY.md)：事件、指标与诊断字段口径。
- [`SKILL_OBSERVABILITY.md`](SKILL_OBSERVABILITY.md)：技能选择与执行范围的观测口径。
- `OBSERVABILITY.md#意图稀疏量化`：Goal 稀疏投影的字段、公式、证据位置与实验性意图系数。

## 界面、治理与身份

- [`harness/tools/web_chat/README.md`](../tools/web_chat/README.md)：Web 控制台说明。
- [`governance/agents.ts.markdown`](governance/agents.ts.markdown)：代码与设计文档同步规范。
- [`identity/`](identity/)：供外部 Agent 运行环境加载的身份与心跳模板；通用 SDK 与 Web 控制台不读取。
