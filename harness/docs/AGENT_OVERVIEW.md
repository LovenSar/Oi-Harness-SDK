# Oi Harness 项目概览

通用智能体 SDK 负责模型、工具、权限、预算、状态、持久化和任务编排的执行契约。领域适配器负责具体任务行为和领域输入输出；知识库保持独立。旧 AOVS 研究工作台、配套旧网关和部署栈已退出当前源码树，不再是运行依赖。

## 当前目录与入口

| 路径 | 职责 |
| --- | --- |
| `harness/src/oi_core/` | 通用执行内核，可独立安装 |
| `harness/src/adapters/` | 模型协议、CTF 与 AWD 领域适配器 |
| `harness/knowledge/` | 技能、知识资料与知识引擎 |
| `harness/tools/kb/` | 知识库索引、构建、检索工具 |
| `harness/tools/deployment/` | 离线验证、源包交付、CTF 工具镜像相关工具 |
| `harness/verification/` | 回归、属性测试、离线基准与形式化模型 |
| `harness/examples/` | 最小 SDK 示例 |

CTF 求解入口仍为 `harness/src/adapters/ctf/champion_agent.py`。平台验证结果应以可信回执为准，不能将模型输出或求解器产物认定为成功。根 Dockerfile 与 compose.yaml 仅提供 CTF 工具镜像的独立构建，不提供旧工作台、网关服务或完整生产部署。

## 运行时与开发文档边界

本文不是解题提示词或知识资源。镜像、模型提示词及知识来源必须显式定义；开发文档不是默认运行输入。修改知识来源或构建上下文应重新核对边界。

## 验证入口

- SDK 快速开始、构建及导入：根 [README](../../README.md)。
- 离线回归：`python -m pytest harness/verification/tests`；知识引擎：`python -m pytest harness/knowledge/knowledge_engine/tests`。
- 本地验证门禁：`python harness/tools/deployment/validate.py`，记录核心测试、知识引擎测试、Python 和 shell 语法与适用的 Compose 配置检查。
- 当前源码与历史设计的区分见[文档索引](README.md)。旧部署说明只作历史追溯；Docker 镜像、真实模型与生产运行不因离线检查通过而自动验收。
