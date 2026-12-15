# 文档索引

本目录是详细设计、开发、诊断、知识库与验证文档的统一入口。根 README 是通用 SDK 的使用入口；旧部署和旧应用说明保留为历史或迁移参考，并不代表当前通用内核的必需依赖。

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

## 项目治理与历史身份

- 根 `README.md` 为仓库入口；根 `AGENTS.md` 是项目工作规范，本地用户版本不纳入本次重构提交。
- [代码与设计同步规范](governance/agents.ts.markdown)。
- [旧智能体身份文件](identity/)：原 HEARTBEAT、IDENTITY、SOUL、USER 文件保持原内容；如有外部运行框架依赖工作区根的固定文件名，应单独提供这些文件。通用 SDK 不读取它们。
- [旧部署与工作台说明](LEGACY_DEPLOYMENT_OVERVIEW.md)：历史参考，所示旧启动、网关与镜像路径并非通用 SDK 当前入口。
