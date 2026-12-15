# Oi-CTF-Harness 开发目录规则草案

> 本文件是开发辅助说明，不是 `AGENTS.md`，不会由项目规则自动发现。由于当前环境缺少实际运行所用的 WorkSwarm/OpenJiuwen SDK，分层规则暂不启用；确认 SDK 不会把它们装入解题提示词后，再按本文件启用。

## 使用方式

开发前先阅读根目录 `AGENTS.md`，再按改动范围查阅本文件和[项目概览](../AGENT_OVERVIEW.md)。根目录约定中的文件规模和按功能提交要求对所有子目录都适用；未来创建任何 `AGENTS.md` 时，必须原文包含这两节，不得只写“继承根目录”。

以下位置是适合建立目录级规则的候选范围。它们目前只有本文件中的规则草案，不代表已经建立自动发现规则。

| 候选规则文件 | 目录职责 | 主要验证入口 |
| --- | --- | --- |
| `harness/tools/deployment/AGENTS.md` | 发布、镜像身份、部署、备份和恢复脚本 | `python harness/tools/deployment/validate.py`；`harness/verification/tests/test_release*.py` |
| `harness/verification/tests/AGENTS.md` | 根目录集成回归、平台 fixture 和资源隔离测试 | `python -m unittest discover -s harness/verification/tests -v` |
| `knowledge/knowledge_engine/AGENTS.md` | 知识模型、导入适配、脱敏、查询与存储 | `python -m unittest discover -s knowledge/knowledge_engine/tests -v` |
| `harness/tools/AGENTS.md` | 本地知识源、索引构建、查询和评测脚本 | `python -m unittest discover -s tests -p test_kb_local.py -v` |
| `docs/AGENTS.md` | 架构、开发、运维与验收文档 | 检查相对链接、命令和源码路径是否有效 |

## 需要外部文档导航的位置

以下目录不能直接放入开发规则文件；需要开发这些部分时，从[项目概览](../AGENT_OVERVIEW.md)和本节读取对应说明：

- `knowledge/`（含 `knowledge/skills/`）：内容会进入解题镜像、知识源或技能上下文，开发说明可能被误当作知识内容。
- `harness/legacy_apps/brain/`：是工作台镜像的构建上下文，目录内文件可能随镜像复制。
- `harness/legacy_apps/brain/aovs/`、`harness/legacy_apps/brain/tests/`：属于上述工作台构建上下文；即使内容面向开发，也必须先验证镜像与运行时是否会加载。

新增或调整这些目录的开发说明时，优先更新本文件或 `docs/AGENT_OVERVIEW.md`，并再次确认说明没有进入运行提示词、知识源或运行源码指纹。

## 按改动类型定位规则

| 任务 | 阅读源码与已有测试 | 注意事项 |
| --- | --- | --- |
| 修改默认解题提示词或提交契约 | `harness/src/adapters/ctf/champion_agent.py`；`harness/verification/tests/test_harness/src/adapters/ctf/champion_agent.py`、`harness/verification/tests/test_production.py` | 通过 mock LLM 测试；不要以生成的 `result.json` 代替平台回执 |
| 修改网关、账本或任务生命周期 | `gateway.py`、`harness/src/adapters/ctf/cortex.py`、`agent_broker.py`；对应 `harness/verification/tests/test_gateway*.py`、`harness/verification/tests/test_harness/src/adapters/ctf/cortex.py`、`harness/verification/tests/test_broker*.py` | 保持可信回执、恢复和能力边界一致 |
| 修改工作台或研究流程 | `harness/legacy_apps/brain/README.md`、对应 `harness/legacy_apps/brain/aovs/` 模块与 `harness/legacy_apps/brain/tests/` | 工作台镜像从 `harness/legacy_apps/brain/` 构建；不要把根目录开发文档搬入该目录 |
| 修改知识来源或索引 | `harness/tools/kb/kb_sources.py`、`knowledge/knowledge_engine/ingest.py`；`harness/verification/tests/test_kb_local.py`、`knowledge/knowledge_engine/tests/` | 采集路径是显式清单；新文档不会自动成为知识源 |
| 修改发布、镜像或恢复行为 | `compose.yaml`、`harness/tools/deployment/`、`docs/RELEASE_ACCEPTANCE.md`；`harness/verification/tests/test_release*.py` | fixture/离线检查不能宣称真实平台或生产验收完成 |

## 启用自动分层前的门槛

1. 在与实际运行一致的隔离环境安装并固定 WorkSwarm/OpenJiuwen 版本。
2. 用本地假模型分别比较没有开发文档、存在根目录和子目录规则文件时的提示词与工具输入；不连接比赛平台或真实模型。
3. 确认规则文件不会被自动拼入解题提示词、技能、知识索引或题目源码指纹。
4. 通过后，才在上表候选目录创建真实 `AGENTS.md`；每份文件列出职责、主要文件、必要验证和本地变更说明，并完整包含根目录要求的“文件规模”“按功能自动提交”两节。

在这些门槛完成前，开发者通过 README 中的链接手动查阅本文档。当前分层属于可审阅草案，不能描述为已启用。
