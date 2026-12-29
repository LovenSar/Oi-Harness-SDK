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

## Goal级意图与上下文编排

OI 是领域无关的长程Goal执行Harness。统一控制链是“完整Goal → 技术顾问拆分 → IntentSlice与EngineerTaskEnvelope → 稀疏上下文投影 → 工程师执行 → 拒答/错误分类 → 顾问安全路由 → Binary Grading → 证据合并 → 下一步Goal”。这些阶段共享同一份Goal状态、代次、Rubric和证据引用，不各自创建独立循环或账本。

DeepSeek类模型作为技术顾问掌握完整Goal和任务图。Astra、Fable或其他工程师模型只接收当前闭环的最小充分上下文、显式授权文件、工具白名单、路径白名单和验收标准，不能读取全局Goal、其他工程师上下文或未授权文件。稀疏投影可以删除无关历史和原始工具输出，但必须保留当前真实目的、授权范围、禁止事项和验收条件。

Goal通过检查点、受控模型接管、代次条件写入和证据门继续执行。上下文接近阈值时生成`ContextHandoff`。同一Provider和同一模型只有在供应商提供可验证句柄时才复用缓存，跨模型使用可序列化前缀或稀疏投影回放，不能把内部KV缓存迁移写成已有能力。

模型可以使用各自版本化的 Prompt profile。实验沿用同一任务、同一验收标准和同一评分规则，同时记录 `prompt_id`、Prompt 版本和模板哈希，避免把不同 Prompt 下的结果误当成同一模型能力的直接横比。稀疏语义上下文只携带目标、当前步骤、成功标准、授权范围、禁止事项、证据引用和下一步动作，原始长日志按引用保留。

实验与接入通过 `SVIP_BASE_URL`、`SVIP_API_KEY`、`SVIP_MODEL_NAME` 配置模型。凭据只从运行环境读取，不写入文档、代码、日志或测试夹具。`MODEL_REFUSAL`、`PROVIDER_CONTENT_FILTER` 与 `INCOMPLETE_REASONING` 分别表示模型拒答、Provider 内容过滤和推理未完成，不能合并为同一失败类别，也不能通过拆题、改词或换模型绕过明确拒绝与过滤。

## Skill、Web 与意图稀疏的量化入口

开源版把“能不能观察到”与“有没有提升效果”分开。Skill 的当前可观察指标是 `total`、`covered`、`coverage`、`depth`、`depth_ratio` 和步骤证据，来源为同一份 SQLite 事件账本的 `skill_selected`、`skill_injected`、`skill_evaluated` 以及工具回执。Web 控制台在“轨迹”页展示这些字段，并支持从步骤跳到原始事件。详见 [Skill 可观测性](harness/docs/SKILL_OBSERVABILITY.md)。

Goal 的意图稀疏量化沿用 `IntentSlice.sparse_projection()`、`EngineerTaskEnvelope` 和 `ContextHandoff` 的实际字段。报告可以计算必需字段保留率、授权完整率、证据完整率和上下文稀疏率，并给出实验性的 `intent_coefficient`。当前 SDK 没有把该系数作为运行时决策字段，页面没有统一展示时也不能把报告值写成已实现能力。字段、单位、公式、证据位置与示例见[运行可观测性中的意图稀疏量化](harness/docs/OBSERVABILITY.md#意图稀疏量化)。

验收时必须同时记录任务、验收标准、Prompt profile 的 `prompt_id`、版本与模板哈希、模型、预算、输入/输出 Token、墙钟和原始事件引用。Skill 或稀疏投影的单次分数不能证明模型能力提升，效果结论需要同任务、同规则、同预算的成对消融。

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

实验和接入使用 `SVIP_BASE_URL`、`SVIP_API_KEY`、`SVIP_MODEL_NAME` 指定模型端点、凭据和模型名。工具调用轨迹、`[config]` 与 `[done]` 汇总写入标准错误，最终回答写入标准输出；运行成功退出码为 0，运行失败为 1，参数、依赖或路径校验失败返回 2。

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

模型协议实现在 `harness/src/adapters/model/`。真实实验和接入只使用 `SVIP_BASE_URL`、`SVIP_API_KEY`、`SVIP_MODEL_NAME`，纯内核、传输层和界面契约测试可以使用模拟模型保持离线运行。Web 控制台和CLI的默认行为以当前配置与源码为准，不把本地端点或具体模型写成默认 backbone。密钥不入库。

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
- [Skill 可观测性](harness/docs/SKILL_OBSERVABILITY.md)
- [知识架构](harness/docs/KNOWLEDGE_ARCHITECTURE.md)
- [Web 控制台说明](harness/tools/web_chat/README.md)
- [最小 SDK 示例](harness/examples/minimal_adapter/README.md)

Web 控制台的页签为对话、轨迹、日志和状态。轨迹页展示单次运行的诊断与时间线，并在连接本机 Router 时按 Worker 槽位分组展示槽位与 Worker 详情；主 Web 控制台不展示 Router 题板，题板接口属于本地控制台 `local_chat_web.py`。通用执行能力由 `oi_core` 提供，CTF 与其他领域的实现位于 `harness/src/adapters/`。
