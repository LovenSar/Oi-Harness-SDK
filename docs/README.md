# 文档索引

本目录是项目详细设计、运维和验收文档的唯一入口。根目录保留仓库入口、项目规则与身份文件，以及用户指定的 `agents.ts.markdown` 代码/文档同步规范；详细架构正文仍归档在本目录。

## 当前有效

先读这两份，它们定义了整体边界：

- [`AGENT_OVERVIEW.md`](AGENT_OVERVIEW.md)：项目用途、源码结构、开发验证入口。
- [`AGENT_RUNTIME_HARNESS.md`](AGENT_RUNTIME_HARNESS.md)：通用运行时的功能包边界、共享契约、当前执行边界、迁移顺序。判断某个模块该不该进内核，看这份。

运行时与架构：

- [`AGENT_ARCHITECTURE.md`](AGENT_ARCHITECTURE.md)：`champion_agent.py` 的运行架构与单题工作流程。
- [`AGENT_BASELINE.md`](AGENT_BASELINE.md)：20 题固定回归集，core 运行实测对照与历史批次记录，改动后的比对标尺。
- [`AGENT_UPGRADE_PLAN.md`](AGENT_UPGRADE_PLAN.md)：从单体解题器升级到可复用 runtime 的分阶段计划与由来。
- [`ARCHITECTURE.md`](ARCHITECTURE.md)：部署拓扑与网关信任边界。
- [`DSH_TRAJECTORY_ARCHITECTURE.md`](DSH_TRAJECTORY_ARCHITECTURE.md)：轨迹数据与诊断投影。
- [`development/COMPONENTS.md`](development/COMPONENTS.md)：组件级说明。

CTF 路由：

- [`CTF_ROUTER_IMPLEMENTATION.md`](CTF_ROUTER_IMPLEMENTATION.md)：Router + Worker 实现契约，接口与文件边界以这份为准。
- [`CTF_ROUTER_GUIDE.md`](CTF_ROUTER_GUIDE.md)：Router 运行方式与当前边界。
- [`离线CTF智能体工具清单.md`](离线CTF智能体工具清单.md)：离线可用工具盘点。

知识库：

- [`KNOWLEDGE_ARCHITECTURE.md`](KNOWLEDGE_ARCHITECTURE.md)：知识库自身的组织方式。
- [`KNOWLEDGE_LOCAL.md`](KNOWLEDGE_LOCAL.md)：本地知识构建的来源与分类。

运维、观测与验收：

- [`OPERATIONS.md`](OPERATIONS.md)：部署与日常运维。
- [`OBSERVABILITY.md`](OBSERVABILITY.md)：事件、指标与诊断字段口径。
- [`RELEASE_ACCEPTANCE.md`](RELEASE_ACCEPTANCE.md)：发布验收要求。
- [`AUDIT.md`](AUDIT.md)：审计记录。
- [`DEPENDENCIES.md`](DEPENDENCIES.md)：第三方依赖与许可证。
- [`API.md`](API.md)：对外接口。

执行计划：

- [`harness对齐阶段5-7执行计划.md`](harness对齐阶段5-7执行计划.md)：剩余 15 个任务的拆分与里程碑，仍在执行。

## 历史归档

[`archive/`](archive/) 下是按时间留存的记录，只作追溯，不再维护，其中的绝对路径和行号对应写作当时的状态。

- [`archive/交接文档.md`](archive/交接文档.md)：182K 交接记录。
- [`archive/ARCHITECTURE-REVIEW.md`](archive/ARCHITECTURE-REVIEW.md)：架构评审。
- [`archive/BS-BRANCH.md`](archive/BS-BRANCH.md)：本机 bs 分支改进索引。描述的是外部分支 `vb @ b3e64a9`，不是本仓库代码树。
- [`archive/MODIFICATIONS-2026-10-28.md`](archive/MODIFICATIONS-2026-10-28.md)：10-28 变更记录。
- [`archive/MODIFICATIONS-2026-10-28-evening.md`](archive/MODIFICATIONS-2026-10-28-evening.md)：10-28 晚间八节迭代账。
- [`archive/README-workswarm-bs.md`](archive/README-workswarm-bs.md)：早期 workswarm 说明。

## 留在根目录的文档

这些文件不在本目录，且不应移动：

- `README.md`：仓库入口，同时被 `MANIFEST.json` 的哈希清单记录，移动会让 `verify_package.py` 报缺失。
- `PLAYBOOK.md`：知识库输入源，不是文档。`tools/build_ctf_cards.py:26`、`tools/kb_sources.py:242`、`knowledge/knowledge_engine/ingest.py:528` 三处按 `root / "PLAYBOOK.md"` 读取，移动会断掉知识构建。
- `AGENTS.md`、`SOUL.md`、`IDENTITY.md`、`USER.md`、`HEARTBEAT.md`：项目规则与智能体身份，由运行框架在固定位置读取。
- [`agents.ts.markdown`](../agents.ts.markdown)：代码与设计文档双向同步及版本治理规则；通用运行时的详细设计见 [`AGENT_RUNTIME_HARNESS.md`](AGENT_RUNTIME_HARNESS.md)。
