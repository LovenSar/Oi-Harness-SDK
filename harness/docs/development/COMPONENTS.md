# 组件地图

本文说明当前仓库的组件位置、入口、依赖方向和常用验证入口。开发前先读根目录 `AGENTS.md`，再按改动范围查阅本文件和[项目概览](../AGENT_OVERVIEW.md)。架构关系见[智能体架构](../AGENT_ARCHITECTURE.md)，运行时契约见[通用运行时契约](../AGENT_RUNTIME_HARNESS.md)。

## 分层和依赖方向

| 层级 | 路径 | 职责 |
| --- | --- | --- |
| 入口与工具 | `main.py`、`harness/tools/` | 命令行、Web 控制台、本地会话、知识构建、维护和验收脚本 |
| 领域与模型适配 | `harness/src/adapters/` | 模型协议适配和 CTF、AWD、DataCon、HarnessBench、编程等任务适配 |
| 通用执行内核 | `harness/src/oi_core/` | 任务驱动、轮次循环、工具、策略、上下文、持久化、事件和编排 |
| 知识与验证 | `harness/knowledge/`、`harness/verification/`、`harness/examples/` | 知识数据和技能卡、测试与基准、形式规格、最小适配器示例 |

`harness/src/oi_core/` 禁止导入任何领域、工具或适配器包。领域通过 `TaskAdapter` 和 `DomainCapabilities` 两个门进入内核，领域包可以通过 `oi_core.adapters` 入口组注册工厂。`harness/tools/arch_guard.py` 检查内核隔离、领域标识泄漏、冻结规则和硬编码平台提交端点。

## 内核组件

| 组件 | 主要文件 | 说明 |
| --- | --- | --- |
| 版本与公开面 | `oi_core/__init__.py`、`versions.py` | 导出运行、任务、结果、工具、策略、存储和可观测类型，维护 SDK 与 schema 版本 |
| 契约 | `contracts.py`、`task_driver.py` | `SessionSpec`、`RunRequest`、`RunResult`、`DomainOutcome`、`RunStatus`、`TaskAdapter`、`TaskDriver`、`TurnDecision` |
| 领域能力门 | `capabilities.py` | `DomainCapabilities` 五个可选字段及其容错装配 |
| 运行时引擎 | `engine/runtime.py`、`engine/loop.py`、`engine/context_prep.py`、`engine/deps.py`、`engine/hooks.py`、`engine/control.py`、`engine/arbitration.py`、`engine/termination.py`、`engine/tools.py` | 运行装配、轮次循环、上下文准备、依赖注入、钩子、控制与终止 |
| 上下文压缩 | `context/_core.py`、`context/llm_compact.py`、`compaction_levels.py` | 微压缩、自动压缩、窗口适配、LLM 压缩和上下文级别 |
| 工具与策略 | `tools/_core.py`、`tools/model_schema.py`、`policy/_core.py`、`policy/deny_rules.py` | `TOOL_SPECS` 注册表、工具校验、策略决策和审批拒绝规则 |
| 持久化与恢复 | `storage/_core.py`、`storage/checkpoints.py`、`storage/archive.py`、`storage/recovery.py`、`storage/atomic.py`、`storage/reset.py`、`storage/message_ledger.py` | `SQLiteRuntimeStore`、WAL 连接、检查点、归档、恢复、原子写入和重置 |
| 审批、对账与任务存储 | `approval_resume.py`、`approval_storage.py`、`domain_*_storage.py`、`reconciliation_storage.py`、`task_storage.py` | 审批恢复、领域审批、领域事件与回执、对账记录和任务状态 |
| 扩展 | `extensions/` | MCP 客户端与传输、生命周期、注解、命名、插件和信任检查 |
| 编排与子任务 | `orchestration/`、`tasks/`、`subtask.py`、`worker.py` | 命令者、邮箱、调度、工作区、任务协议、子任务内核和子进程接口 |
| 可观测性 | `observability/` | 事件策略、指标、探针、跨度、技能轨迹投影和轨迹读取 |
| 其他内核服务 | `artifacts.py`、`budget.py`、`deadlines.py`、`directives.py`、`file_versions.py`、`memory.py`、`note_memory.py`、`planner.py`、`plan_mode.py`、`reinjection.py`、`resources/`、`scheduling/`、`skills.py`、`transport/`、`verifier.py` | 工件、预算、期限、指令、文件版本、记忆、计划、重新注入、资源、调度、技能、传输和验证器 |

## 适配器组件

| 组件 | 主要位置 | 说明 |
| --- | --- | --- |
| 模型协议 | `adapters/model/openai_chat.py`、`anthropic_messages.py` | OpenAI Chat 和 Anthropic Messages 模型适配 |
| CTF 单任务 | `adapters/ctf/champion_agent.py`、`ctf_run_adapter.py`、`ctf_runtime.py`、`ctf_tools/registry.py` | 单任务入口、`CTFRunAdapter`、运行装配和工具绑定 |
| CTF 工具 | `adapters/ctf/ctf_tools/` | 文件、Shell、浏览器、知识检索和工具注册表 |
| CTF Router | `adapters/ctf/ctf_router/` | 控制平面、平台模块、Worker、调度、看板、校验、提交和对账 |
| 平台回执 | `adapters/ctf/platform_receipts.py`、`router_archiver.py`、`ctf_router/ctfy.py`、`platform.py`、`submission.py` | 平台端点、请求体、回执语义、提交协调和归档 |
| 其他领域 | `adapters/awd/`、`datacon/`、`harnessbench/`、`programming.py`、`capability_router.py` | 其他领域适配和能力路由 |
| 适配器注册 | `oi_core/adapter_registry.py`、`adapter_contract.py`、`adapter_protocol.py` | 入口组发现、加载和契约校验 |

## 入口与界面

| 入口 | 主要位置 | 说明 |
| --- | --- | --- |
| 根启动器 | `main.py` | 转发到 `harness.tools.cli.main` |
| 命令行与 Web 启动 | `harness/tools/cli.py` | 无位置参数或文件路径时启动 Web 控制台，位置提示词走单次运行 |
| Web 控制台 | `harness/tools/web_chat/` | HTTP 与 SSE 服务、会话、作业、模型提供方、页面和轨迹视图 |
| 本地会话核心 | `harness/tools/local_chat.py` 及 `local_chat_*.py` | 本地会话、输入队列、审批、运行记录、回环 Web 界面库、Router 看板投影及进程控制 |
| CTF Worker | `harness/tools/ctf_worker_main.py` | Router 启动的单题 Worker 入口 |
| 知识工具 | `harness/tools/kb/` | `kb_build.py`、来源、索引、查询、评测和技能卡构建 |
| 验收与维护 | `harness/tools/offline_acceptance/`、`deployment/`、`arch_guard.py`、`verify_package.py`、`agent_metrics.py` | 离线验收、部署验证、崩溃演练、架构守卫、清单校验和指标汇总 |

## 知识与验证

`harness/knowledge/` 存放语料、知识数据、技能卡和 `knowledge_engine/`。知识构建入口是 `harness/tools/kb/kb_build.py`，默认输出到仓库根目录的 `knowledge_local/`，包含 `corpus/`、`manifest.json` 和 `index/knowledge.sqlite`。知识引擎单元测试位于 `harness/knowledge/knowledge_engine/tests/`。

`harness/verification/tests/` 存放核心、适配器和工具回归测试。`harness/verification/bench/` 存放知识检索与消融基准。`harness/verification/specs/` 存放 TLA+ 与 Alloy 规格，`harness/verification/lean/` 存放 Lean 工件。真实模型和崩溃验证脚本位于 `harness/verification/tests/e2e/`，判据见[验证规格](../VERIFICATION_RUBRIC.md)。

## 当前开发规则文件

仓库追踪的目录规则文件包括根 `AGENTS.md`、`harness/AGENTS.md`、`harness/docs/AGENTS.md`、`harness/knowledge/AGENTS.md`、`harness/verification/AGENTS.md`、`harness/verification/tests/AGENTS.md`、`harness/tools/AGENTS.md`、第三方离线工具包 `harness/tools/vendor/CTF_Agents_Tools/AGENTS.md` 和书稿 `oi-sdk-book/AGENTS.md`。这些文件分别管理源码、运行时文档、知识数据、验证测试、工具和书稿的文档传播与验收边界。未设置更近规则文件的目录继续继承最近的上级 `AGENTS.md`。新建目录规则文件时应写明职责、主要文件、验证入口，并完整包含根目录要求的“文件规模”和“按功能自动提交”两节。

`harness/docs/` 和开发规则文件不属于运行输入。不要把开发说明写入 `harness/knowledge/` 中会进入知识索引或技能上下文的数据文件。

## 按改动定位

| 改动类型 | 主要源码 | 相关测试或检查 |
| --- | --- | --- |
| 运行契约、任务驱动和生命周期 | `oi_core/contracts.py`、`task_driver.py`、`engine/loop.py`、`engine/runtime.py` | `test_runtime_contracts.py`、`test_task_driver.py`、`test_agent_runtime.py`、`test_agent_runtime_engine.py` |
| 领域能力门 | `oi_core/capabilities.py`、`adapters/ctf/ctf_run_adapter.py` | `test_domain_capabilities_wiring.py`、`test_ctf_run_adapter.py` |
| 工具、策略和审批 | `oi_core/tools/_core.py`、`policy/`、`approval_*.py` | `test_tool_call_validation.py`、`test_agent_runtime_policy.py`、`test_deny_rule_variants.py`、`test_approval_receipt_split.py` |
| 上下文压缩 | `oi_core/context/_core.py`、`engine/context_prep.py`、`compaction_levels.py` | `test_auto_compact.py`、`test_compaction_budget.py`、`test_context_compaction_split.py` |
| 存储、恢复和归档 | `oi_core/storage/`、`task_storage.py`、`reconciliation_storage.py` | `test_runtime_storage.py`、`test_atomic_durability.py`、`test_process_crashes.py`、`test_storage_recovery_split.py` |
| 命令行和 Web 控制台 | `harness/tools/cli.py`、`web_chat/` | `test_main_launcher.py`、`test_cli_inline_prompt.py`、`test_web_chat.py`、`test_trace_page.py` |
| 本地会话 | `harness/tools/local_chat*.py` | `test_local_chat.py`、`test_local_chat_web.py`、`test_local_chat_router.py`、`test_local_chat_events.py` |
| CTF 单任务和工具 | `adapters/ctf/champion_agent.py`、`ctf_run_adapter.py`、`ctf_tools/` | `test_champion_agent_core_runtime.py`、`test_ctf_run_adapter.py`、`test_ctf_tool_registry.py`、`test_ctf_tools_spec.py` |
| CTF Router 和 Worker | `adapters/ctf/ctf_router/`、`harness/tools/ctf_worker_main.py` | `test_ctf_router_core.py`、`test_ctf_router_submission.py`、`test_ctf_worker_main.py`、`test_ctf_router_integration.py` |
| 知识构建与检索 | `harness/tools/kb/`、`harness/knowledge/knowledge_engine/` | `test_kb_local.py`、`harness/knowledge/knowledge_engine/tests/` |
| 架构、清单和发布检查 | `harness/tools/arch_guard.py`、`deployment/validate.py`、`deployment/build_source_package.py`、`verify_package.py` | `test_arch_guard.py`、`test_validation_gate.py` |

通用验证顺序为 `python -m pytest harness/verification/tests -q` 和 `python -m pytest harness/knowledge/knowledge_engine/tests -q`。修改发布、网络、持久化或模型调用路径时，还需执行[发布验收门槛](../RELEASE_ACCEPTANCE.md)中对应的检查和真实环境验收。
