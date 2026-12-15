# Oi-CTF-Harness 智能体项目概览

> 本文只面向开发者和编程助手，解释源码结构与开发验证入口。它不属于解题提示词、知识库或运行规则。

## 项目用途

Oi-CTF-Harness 包含 CTF 解题运行链路、研究工作台与任务网关，也保留若干独立的实验工具。默认部署入口是根目录的 `compose.yaml`。

主要运行链路如下：

```text
管理页面与研究工作台（harness/legacy_apps/brain/）
        │ 经过内部认证的任务请求
        ▼
可信网关（gateway.py、harness/src/adapters/ctf/cortex.py、agent_broker.py）
        │ 固定镜像、限时和单任务能力
        ▼
短生命周期解题容器（harness/src/adapters/ctf/champion_agent.py）
        ├── 模型调用
        ├── 授权目标与题目附件
        └── 通过网关提交答案并记录平台回执
```

运行权限和可信回执的边界以[架构说明](ARCHITECTURE.md)为准。求解器产物本身不代表平台已接受答案；需要网关记录的平台回执才能作为成功依据。任务装载、工具循环和知识库联动见[智能体工作架构与知识库联动](AGENT_ARCHITECTURE.md)。

## 主要目录与入口

| 路径 | 职责 | 开发时先看 |
| --- | --- | --- |
| `harness/src/adapters/ctf/champion_agent.py`、`agent_broker.py` | 解题循环、模型请求与任务能力约束 | `harness/verification/tests/test_harness/src/adapters/ctf/champion_agent.py`、`harness/verification/tests/test_production.py` |
| `gateway.py`、`harness/src/adapters/ctf/cortex.py`、`execution_gateway.py` | 排队、持久状态、执行隔离、回执收割 | `harness/verification/tests/test_gateway.py`、`harness/verification/tests/test_harness/src/adapters/ctf/cortex.py`、`harness/verification/tests/test_broker_lifecycle.py` |
| `harness/legacy_apps/brain/aovs/`、`harness/legacy_apps/brain/app.py` | 本地研究工作台、Web 服务、研究任务和工作区 | `harness/legacy_apps/brain/README.md`、`harness/legacy_apps/brain/tests/` |
| `compose.yaml`、`harness/tools/deployment/` | 唯一生产部署入口，以及构建、发布、备份、恢复和离线验证 | `docs/RELEASE_ACCEPTANCE.md`、`harness/tools/deployment/validate.py` |
| `knowledge/`、`knowledge/knowledge_engine/` | 解题镜像知识资料；独立的知识图谱导入、存储和查询代码 | `knowledge/knowledge_engine/tests/`、`harness/verification/tests/test_kb_local.py` |
| `harness/tools/kb/` | 本地知识源整理、索引、评测与查询脚本 | `harness/verification/tests/test_kb_local.py` |

`harness/src/adapters/ctf/champion_agent.py` 在 `build_system_prompt()` 中组装默认解题提示词，并在解题入口构造 system 消息。本文档不在解题工作目录，也不参与该提示词组装。

## 运行时与开发文档的边界

- 根目录 `docs/` 不在解题镜像的显式复制清单中；工作台镜像的构建上下文是 `harness/legacy_apps/brain/`，因此根目录文档也不进入该镜像。
- 当前本地知识构建器从指定的外部题库归档、技能、方法卡、分类知识子目录和 MITRE 数据读取；`knowledge_engine` 适配器使用记录、映射、分类知识和指定资源目录。`docs/` 不在这些来源中。
- 本次开发环境没有安装 `openjiuwen` / `workswarm`。因此尚未通过真实 SDK 验证其是否存在额外的 `AGENTS.md` 自动发现行为；当前文档不会新增或修改任何 `AGENTS.md`。

以上边界来自当前 Compose、Dockerfile、知识采集代码和指纹代码。若改变构建上下文、复制清单、知识来源或运行 SDK，应重新核对边界。

## 验证入口和当前限制

- 常规离线回归：`python harness/tools/deployment/validate.py`。它执行核心与工作台单元测试、Python 语法、前端和 shell 检查；验证报告写入 `verification/`。
- 生产验收清单：[`RELEASE_ACCEPTANCE.md`](RELEASE_ACCEPTANCE.md)。离线回归不能替代真实镜像构建、Docker 故障演练、平台联调、备份恢复和持续运行验收。
- 默认解题提示词的本地 mock 回归位于 `harness/verification/tests/test_harness/src/adapters/ctf/champion_agent.py` 和 `harness/verification/tests/test_production.py`；修改提示词契约时应运行相关测试。
- `harness/tools/verify_package.py` 检查交付清单与文件哈希。若源码或文档有意变更，应先阅读发布验收约束，不能为消除清单差异而直接重生成清单。

README 和架构说明描述的是当前默认产品路径。对照源码发现差异时，以实际入口、配置和测试为准，并同步修正文档。
