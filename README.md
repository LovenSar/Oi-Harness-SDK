# Oi Harness · 通用 Agent SDK

领域无关的智能体执行内核（Oi Core）与可独立扩展的领域适配器。内核负责执行循环、上下文、工具契约、权限、预算、持久化与任务编排；模型协议和领域知识由外层提供。

## 项目结构

```text
harness/
  src/
    oi_core/          # 可独立安装的通用执行内核
    adapters/         # 模型协议、CTF 与 AWD 领域适配器
    agent_runtime/    # 待拆分的原运行时兼容与领域实现
  knowledge/          # 知识数据、技能卡、知识引擎
  verification/
    tests/            # 回归与属性测试
    bench/            # 离线基准与场景
    specs/            # TLA+ / Alloy 模型
    lean/             # Lean 验证工件
  docs/               # 设计、开发、验证与历史记录
  examples/           # 最小适配器示例
  tools/              # 维护、知识构建和待拆分的旧会话/部署工具
  legacy_apps/        # 隔离的旧 AOVS 工作台，暂未退役
```

根目录仅保留仓库入口、构建与版本管理文件，以及仍供旧部署使用的 Docker/Compose 配置。旧应用不是 SDK 的依赖，也不进入 `oi_core` 安装包。

## 本地 SDK 与离线验证

要求 Python 3.11+。在仓库根目录执行：

```bash
python -m pip install -e .
python -m harness.examples.minimal_adapter
# echo: hello sdk

python -m pip install -r harness/verification/requirements-dev.txt
python -m pytest harness/verification/tests --collect-only -q
python harness/tools/arch_guard.py
python harness/tools/verify_package.py
```

模型协议实现在 `harness/src/adapters/model/`。实际 provider、模型及密钥通过本地配置或环境变量选择，密钥不入库。离线测试使用模拟模型与工具，不要求访问外部模型服务。

知识库构建与检索入口：

```bash
python harness/tools/kb/kb_build.py --out knowledge_local
python harness/verification/bench/kb_benchmark.py --index knowledge_local/index/knowledge.sqlite --k 5
```

生成的 `knowledge_local/` 是本地运行数据，不属于 Git 源码。

## 文档导航

- [设计与验证索引](harness/docs/README.md)
- [通用运行时契约](harness/docs/AGENT_RUNTIME_HARNESS.md)
- [知识架构](harness/docs/KNOWLEDGE_ARCHITECTURE.md)
- [最小 SDK 示例](harness/examples/minimal_adapter/README.md)
- [旧部署说明（历史参考，非当前通用 SDK 快速开始）](harness/docs/LEGACY_DEPLOYMENT_OVERVIEW.md)

兼容层与旧应用仅完成隔离和已验证的局部退役；完整剥离及真实外部模型、Docker 发布验收尚未完成。
