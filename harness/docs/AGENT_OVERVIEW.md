# Oi Harness 项目概览

Oi Harness 由通用智能体执行内核 `oi_core`、领域与模型适配器以及外层工具组成。内核负责轮次循环、模型与工具契约、上下文压缩、权限、预算、持久化、事件账本和任务编排。领域适配器通过 `TaskAdapter` 与 `DomainCapabilities` 接入内核，提供任务输入、运行装配和领域验收规则。知识库、命令行、Web 控制台和验收脚本位于内核与适配器之外。

## 当前目录与入口

| 路径 | 职责 |
| --- | --- |
| `harness/src/oi_core/` | 通用执行内核，可独立安装，公开接口见 `oi_core/__init__.py` |
| `harness/src/adapters/` | 模型协议适配器和 CTF、AWD、DataCon、HarnessBench、编程等适配器 |
| `harness/knowledge/` | 知识数据、技能卡和 `knowledge_engine` 知识引擎 |
| `harness/tools/` | 命令行入口、Web 控制台、本地会话、知识构建、部署验证与维护脚本 |
| `harness/verification/` | 回归与属性测试、离线基准、TLA+ 与 Alloy 规格、Lean 工件和端到端脚本 |
| `harness/examples/` | 最小适配器示例 |

根目录 `main.py` 转发到 `harness.tools.cli.main`。`harness/tools/cli.py` 是本地 Web 控制台与单次命令行提示的统一启动器。CTF 单任务入口是 `harness/src/adapters/ctf/champion_agent.py`，Router 控制平面位于 `harness/src/adapters/ctf/ctf_router/`，Router Worker 入口是 `harness/tools/ctf_worker_main.py`。根 `Dockerfile` 与 `compose.yaml` 只提供 CTF 工具镜像的独立构建，不提供完整生产部署。

## 运行时与文档边界

`harness/docs/` 下的文档不属于运行输入。默认模型提示词、技能卡和知识来源由源码与知识数据显式定义。`harness/knowledge/` 中的内容会进入知识索引或技能上下文，开发和验证说明不应写入该目录的运行数据。配置示例见根 `.env.example`，实际值由运行环境提供。

## 验证入口

- SDK 安装与快速开始见根 [README](../../README.md)。
- 回归测试：`python -m pytest harness/verification/tests -q` 和 `python -m pytest harness/knowledge/knowledge_engine/tests -q`。
- 离线验收报告：`python -B -m harness.tools.offline_acceptance`，未安装源码包时加 `PYTHONPATH=harness/src`。
- 本地验证门禁：`python harness/tools/deployment/validate.py`。
- 架构约束：`python harness/tools/arch_guard.py`。
- 交付清单校验：`python harness/tools/verify_package.py`。

离线验收、单元测试和交付清单校验不替代真实模型、真实平台、镜像构建与生产负载验收。具体边界见[发布验收门槛](RELEASE_ACCEPTANCE.md)。
