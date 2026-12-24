# Oi Harness · 通用 Agent SDK

领域无关的智能体执行内核（Oi Core）与可独立扩展的领域适配器。内核负责执行循环、上下文、工具契约、权限、预算、持久化与任务编排；模型协议和领域知识由外层提供。

## 设计范式：从模型输出到证据驱动的任务验收

![Oi Harness 设计范式：领域能力外置、统一执行内核、证据驱动验收](harness/docs/figures/oi-design-paradigm.png)

[查看矢量原图（SVG）](harness/docs/figures/oi-design-paradigm.svg)

**模型提出候选，内核约束执行，领域根据判据和证据验收结果。**

- **领域无关：** 领域适配器通过 `TaskAdapter` 与 `DomainCapabilities` 提供领域任务、能力和判据。同一个 Oi Core 不直接依赖 CTF 或编程领域。
- **证据追溯：** 配置持久化后，执行事件、工具调用与结果、工件及检查点可共同构成核验依据；领域结论携带 `authority` 和 `evidence_refs`，支持回溯核对。
- **验收与执行分离：** `RunResult` 描述运行终态，`DomainOutcome` 描述领域验收结论。模型输出或运行结束不等于任务成功，接受结论必须具有规定的可信判定方和非空证据引用。证据不足时，由领域规则决定继续、拒绝、待复核或未评估。

图中上方为基础模型—工具循环的抽象对照，不代表其他智能体框架都缺少这些能力。这里的可追溯范围是可观察的执行事实与证据引用，不是模型的隐性思考过程，也不代表证据天然完整或结论绝对正确。

## 项目结构

```text
harness/
  src/
    oi_core/          # 可独立安装的通用执行内核
    adapters/         # 领域与平台适配器（CTF、DataCon、AWD、HarnessBench、编程）、模型与运行适配器、能力路由
  knowledge/          # 知识数据、技能卡、知识引擎
  verification/
    tests/            # 回归与属性测试
    bench/            # 离线基准与场景
    specs/            # TLA+ / Alloy 模型
    lean/             # Lean 验证工件
  docs/               # 设计、开发、验证与历史记录
  examples/           # 最小适配器示例
  tools/              # CLI、Web 控制台、本地会话、知识构建、验收与维护工具
```

根目录保留仓库入口（`main.py`）、构建与版本管理文件，以及供 CTF 工具镜像独立构建的 Docker/Compose 配置。

## 启动 Web 控制台

在仓库根目录执行：

```bash
python main.py                 # 启动并打开浏览器，Ctrl+C 停止
python main.py --check         # 只做依赖检查
python main.py --status        # 查看当前端口的实例
python main.py --stop          # 停止实例并释放端口
```

`main.py` 是 `harness/tools/cli.py` 的根目录入口，默认监听 `127.0.0.1:8767`。其余参数与说明见 [Web 控制台说明](harness/tools/web_chat/README.md)。

## 单次命令行测试

在仓库根目录直接传入提示词，会以无头模式运行一次对话并把最终回答打印到标准输出：

```bash
python main.py "用一句话说明这个仓库是做什么的"
python main.py "列出当前目录文件" --workdir _temp/my_test
```

默认模型端点为 `http://127.0.0.1:3425/v1`，模型为 `opencode-go/deepseek-v4.1-flash`。工具调用轨迹、`[config]` 与 `[done]` 汇总写入标准错误，最终回答写入标准输出；运行成功退出码为 0，运行失败为 1，参数、依赖或路径校验失败返回 2。

可用 `--base-url`、`--model`、`--workdir`、`--prompt-file`、`--reasoning`、`--context-window`、`--compact-budget`、`--deadline-epoch` 覆盖默认值。不指定工作目录时，每次在 `_temp/cli_chat/run-<时间>-<pid>` 创建独立目录。参数若是已存在的文件路径，仍按原方式读取提示词文件并启动 Web 控制台。

### 用 Promptfoo 与 Langfuse 调试

批量调试验证可以用 Promptfoo 驱动同一条 `python main.py "<prompt>"` 路径，用 Langfuse 查看每次模型与工具调用的轨迹：

```bash
# 已安装 Promptfoo 0.128.0 到 _temp/oi-promptfoo 时
node _temp/oi-promptfoo/node_modules/promptfoo/dist/src/main.js eval -c harness/tools/promptfoo/promptfooconfig.yaml --no-cache --max-concurrency 1
```

配置在 `harness/tools/promptfoo/promptfooconfig.yaml`，Python provider 为 `harness/tools/promptfoo/provider.py`，每个用例启动一次 `main.py` 并解析回答、退出码与 token 用量。设置 `LANGFUSE_HOST`、`LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY`，或 `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` 与 `OTEL_EXPORTER_OTLP_TRACES_HEADERS` 后，CLI 会把根 span、模型 generation 和工具 span 通过 OTLP/HTTP 发往 Langfuse；未设置时零请求、不改变原有输出。详见 [Promptfoo + Langfuse 调试说明](harness/tools/promptfoo/README.md)。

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

模型协议实现在 `harness/src/adapters/model/`。单次 CLI、Promptfoo 与端到端测试使用本机模型端点 `http://127.0.0.1:3425/v1` 与模型 `opencode-go/deepseek-v4.1-flash`；Web 控制台在没有显式参数或环境变量时读取 `openai_chat.py` 的默认配置。纯内核、传输层和界面契约测试使用模拟模型，保持离线运行。密钥不入库。

知识库构建与检索入口：

```bash
python harness/tools/kb/kb_build.py --out knowledge_local
python harness/verification/bench/kb_benchmark.py --index knowledge_local/index/knowledge.sqlite --k 5
```

生成的 `knowledge_local/` 是本地运行数据，不属于 Git 源码。

## 文档导航

- [设计与验证索引](harness/docs/README.md)
- [通用运行时契约](harness/docs/AGENT_RUNTIME_HARNESS.md)
- [CTF Router 指南](harness/docs/CTF_ROUTER_GUIDE.md)
- [可观测性与轨迹](harness/docs/OBSERVABILITY.md)
- [知识架构](harness/docs/KNOWLEDGE_ARCHITECTURE.md)
- [Web 控制台说明](harness/tools/web_chat/README.md)
- [最小 SDK 示例](harness/examples/minimal_adapter/README.md)

Web 控制台的页签为对话、轨迹、日志和状态。轨迹页展示单次运行的诊断与时间线，并在连接本机 Router 时按 Worker 槽位分组展示槽位与 Worker 详情；主 Web 控制台不展示 Router 题板，题板接口属于本地控制台 `local_chat_web.py`。通用执行能力由 `oi_core` 提供，CTF 与其他领域的实现位于 `harness/src/adapters/`。
