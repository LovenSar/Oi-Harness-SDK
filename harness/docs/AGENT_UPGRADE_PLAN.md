# Oi-CTF-Harness 智能体能力升级计划

> **历史版本说明：** 本文保留当时的回归/升级记录，旧 Runtime 路径仅用于 Git 历史定位。现行源码以根 README 和 oi_core、adapters 为准。

## 1. 目标与判断

当前 `champion_agent.py` 是一个可运行的 CTF 解题器，但不是成熟的 agent runtime。主要差距不在模型，而在四层工程能力：

1. 知识库没有真正进入托管运行链路。
2. 单循环、单工具调用，没有显式计划和动态重规划。
3. 检索、记忆、验证都是启发式，缺少可测量的反馈。
4. 工具面和评测体系窄，难以稳定迭代。

本计划的目标是把现有单体 champion 逐步升级为可复用、可度量、可回滚的解题 runtime，先用 CTF Arena 验证，再扩展到 AWD 和真实攻防场景。

### 1.1 成功标准

| 指标 | 当前基线 | 目标 | 测量方式 |
| --- | --- | --- | --- |
| CTF Arena 干净批次解出率 | 上一轮 36/70，受平台中断影响，不能作为干净基线 | 先建立干净基线，再提升 10 个百分点 | 固定模型、固定镜像、固定题集，平台错误单独归类 |
| 托管运行知识库可用率 | `kb_search` 索引未确认进入镜像 | 100% 运行可检索 | 镜像内 smoke test，10 条症状查询全部有结果 |
| 症状型检索 hit@5 | 现有 65 条查询偏编号/题名，不能代表症状检索 | 在独立 held-out 集上达到基线 +20 个百分点 | `harness/tools/kb/kb_eval.py` 扩展 held-out 集 |
| 已解题目回归 | 无稳定回归集 | 已解题不因升级回退 | 20 题固定回归集，逐题对比 |
| 单题工具调用数 | 无统计 | 不高于基线，或解出率提升时允许上浮 20% | `result.json` + 轨迹日志 |
| 单题 token/耗时 | 无统计 | 不超过基线 2 倍 | 模型调用计数和耗时日志 |
| 提交误判 | 依赖平台回执和 3 次上限 | 假 flag/占位符不进入提交 | 验证器测试集 |
| 平台中断恢复 | 重启后从头开始 | 支持 checkpoint 和续跑 | 模拟重启测试 |

### 1.2 不在本阶段做

- 不直接复用网上泄漏的 Claude Code 源码。只借鉴公开可见的运行时分层和交互模式。
- 不重写 `gateway.py`、`cortex.py` 和 CTFY-0001 平台契约。
- 不改变 `result.json` schema 3 的语义，不改变平台提交路径。
- 不在本阶段训练或微调模型。
- 不引入 LangGraph、CrewAI 等重型框架作为主链；用轻量状态机加现有 `oi_core.storage.atomic`，避免镜像膨胀和调试成本。
- 不把 AWD/AD/云渗透作为第一阶段目标；先保证 CTF Arena 主链稳定。

## 2. 目标架构

升级后的执行链仍然以 `champion_agent.py` 为入口，但把“想、做、验、记”拆开。当前唯一正常运行模式是 `CHAMPION_RUNTIME=core`（默认），逐轮通过共享 `AgentRuntime` 执行 CTF 模型与工具调用，保留 schema 3、题目验证和平台回执规则。旧的 v2 运行内核已裁撤：显式 `CHAMPION_RUNTIME=v2` 会被明确拒绝并给出迁移提示；来自 v2 的残留检查点也不再静默续跑。旧 v1 循环同样已裁撤：显式 `CHAMPION_RUNTIME=v1` 或来自 v1 的残留检查点返回 `runtime_v1_retired`，不静默降级。

```mermaid
flowchart LR
  T["task.json<br/>context_seed.json"] --> P["Planner<br/>初始假设 / TODO"]
  P --> E["Executor<br/>选择工具 / 分批执行"]
  E --> TR["Tool Registry<br/>schema / 权限 / 超时"]
  TR --> LT["本地工具<br/>bash / 文件 / 浏览器"]
  TR --> MCP["MCP / Skill<br/>可选本地工具"]
  LT --> O["Observation<br/>结果 / 错误 / 证据"]
  MCP --> O
  O --> V["Verifier<br/>格式 / 复现 / 平台回执"]
  V -->|"未通过"| P
  V -->|"通过"| S["submit_flag"]
  O --> C["Context Manager<br/>摘要 / 证据 / 失败路径"]
  C --> P
  C --> B["blackboard.json<br/>结构化工作记忆"]
  S --> R["result.json"]
  K["知识库索引<br/>FTS5 + metadata"] --> TR
```

四个核心对象：

- **Plan**：初始攻击假设、待办列表、当前阶段、预算和停止条件。
- **Observation**：工具结果、证据引用、失败原因、下一步候选。
- **Verifier**：提交前的确定性检查，不信任模型自评。
- **Working Memory**：跨轮保留的事实、假设、失败路径和产物，不再只靠最近 16 条消息。

## 3. 分阶段计划

### 阶段 0：基线、埋点和回滚开关（2 到 3 天）

目的：先知道现在到底差在哪，避免用感觉优化。

工作项：

- 运行模式开关现为 `CHAMPION_RUNTIME=core`（唯一合法值）；`v1`/`v2` 均已裁撤，显式设置会被入口拒绝，不再作为可选值。另有 `CHAMPION_PLANNER=1|0` 等功能开关。
- 新增 `harness/tools/agent_metrics.py`，从 `result.json`、运行日志和平台记录提取：解出/部分解出、工具调用数、模型调用数、token、耗时、停止原因、提交次数、平台错误。
- 新增失败分类：`platform_error`、`no_model`、`llm_error`、`parse_error`、`attempts_exhausted`、`max_turns`、`wrong_answer`、`incomplete`。
- 选 20 题固定回归集。CTF Arena 题目元数据全部标为 `web`，因此回归集按难度和已知失败类型分层；Pwn/Crypto/Reverse 另建专项集，不和 CTF Arena 混算。记录当前 v4 镜像基线。
- 把平台重启、排队、401/504 与 agent 自身失败分开统计。

交付物：

- `harness/tools/agent_metrics.py`
- `docs/AGENT_BASELINE.md`
- `harness/verification/tests/test_agent_metrics.py`

验收：

- 同一份日志重复解析结果一致。
- 20 题基线可复现，平台错误不混入 agent 解出率。
- core 为默认路径；v2 已裁撤并在入口明确拒绝。

### 阶段 1：知识库真正进入镜像（3 到 5 天）

目的：先解决“本地 65/65，托管运行没索引”的断层。

工作项：

- 修改 `Dockerfile`：在 `COPY knowledge/ /app/knowledge/` 之后，复制 `knowledge_local/corpus/` 和 `knowledge_local/index/knowledge.sqlite` 到镜像内的稳定路径。
- 设置镜像内 `CTFY_KB_ROOT` 和 `CTFY_KB_INDEX`；保留 `CTFY_KB_DIR` 指向 `/app/knowledge`，用于 case card 和主题卡。
- 启动时检查索引是否存在、文档数、chunk 数；缺失时明确日志，不静默降级。
- `kb_search` 增加空结果提示，避免模型把“没有命中”当成“没有知识”。
- `read_case_dossier` 增加路径校验和缺文件提示。
- 为镜像内路径增加测试，不依赖开发机绝对路径。

交付物：

- `Dockerfile` 变更
- `harness/verification/tests/test_kb_hosted.py`
- `docs/KNOWLEDGE_ARCHITECTURE.md` 更新“当前基线”

验收：

- 在镜像内执行 `kb_search` 和 `read_case_dossier`，各 10 条查询有结果。
- 10 条症状型查询至少 8 条命中相关文档，而不是只命中编号。
- 镜像体积增加不超过 30MB。
- 打包后 `load_case_card`、`load_playbook`、`load_relevant_knowledge` 不回归。

### 阶段 2：运行时状态机（1.5 到 2 周）

> 现状注记：本阶段规划的 `agent_runtime/` 包已并入默认 `core` 模式；当初作为独立可选模式的 v2 内核与 v1 旧循环均已裁撤，不再可启用。下列 v1/v2 A/B 表述为历史规划口径。

目的：把单循环改成 plan-act-observe-verify 状态机。

工作项：

- 新增 `agent_runtime/` 包：
  - `state.py`：运行状态、预算、停止原因、checkpoint。
  - `planner.py`：初始计划、TODO、动态重规划。
  - `executor.py`：工具选择、串行/并行执行、错误归一化。
  - `context.py`：消息压缩、证据摘要、artifact spill。
  - `memory.py`：blackboard schema v2。
- `champion_agent.py` 只保留入口、平台协议和 v1 兼容层；新逻辑通过 feature flag 启用。
- 计划不再是第 12 轮一次性 replan，而是满足以下条件时触发：
  - 连续 N 轮无新证据。
  - 同一命令重复达到阈值。
  - 当前假设被证伪。
  - 工具连续失败。
- 每轮允许多个工具调用；只对无状态、只读工具并行，写操作和提交保持串行。
- 上下文管理：
  - 超过消息预算时生成结构化摘要，不直接丢弃早期事实。
  - 大输出写入工作区 artifact，消息里只保留摘要和路径。
  - 证据、失败路径、凭据、端口、URL 继续进入 blackboard，但增加来源和置信度。
- 保留 v1 作为回退路径，默认先用 v1，v2 通过 A/B 后切换。

交付物：

- `agent_runtime/*.py`
- `harness/verification/tests/test_agent_runtime_state.py`
- `harness/verification/tests/test_agent_planner.py`
- `harness/verification/tests/test_agent_context.py`
- `harness/verification/tests/test_agent_memory.py`
- `docs/AGENT_ARCHITECTURE.md` 更新

验收：

- 20 题固定集上，v2 解出率不低于 v1；若持平，工具调用数或 token 至少一项下降 15%。
- 不出现“计划丢失”“重复执行同一条命令直到上限”的轨迹。
- 平台重启后可以读取 checkpoint 恢复，而不是从零开始。
- v1 回退开关可用。

### 阶段 3：工具注册与 MCP/Skill 层（1 周）

目的：把工具从“文本 JSON 约定”升级为可校验、可扩展的接口。

工作项：

- `agent_runtime/tools.py`：工具注册表，每个工具声明 JSON Schema、超时、是否只读、是否需要网络、是否可并行、输出上限。
- 优先使用模型原生 tool calls；DSML/JSON 文本协议保留为 fallback。
- 工具错误统一为结构化对象：`error_type`、`message`、`retryable`、`hint`。
- `agent_runtime/mcp_client.py`：只支持本地 stdio MCP，先接 2 到 3 个安全工具；不默认接外部网络服务。
- `agent_runtime/skills.py`：读取仓库内 `skills/*/SKILL.md`，按题型注入最小技能卡，不把所有技能塞进 system prompt。
- 浏览器工具补充网络请求日志、截图、DOM 摘要和请求重放；先做只读能力。
- 增加权限层：高风险工具（提交、写文件、外联）默认需要显式允许；在 CTF 沙箱内可放宽，但不能没有边界。

交付物：

- `agent_runtime/tools.py`
- `agent_runtime/mcp_client.py`
- `agent_runtime/skills.py`
- `harness/verification/tests/test_tool_registry.py`
- `harness/verification/tests/test_mcp_client.py`

验收：

- 至少 3 个工具通过 schema 校验并被模型实际调用。
- 工具参数错误不会导致整轮崩溃，返回可重试提示。
- 至少 1 个 MCP 工具在测试题中完成一次真实调用。
- 提示注入测试中，目标页面内容不能直接触发高风险工具。

### 阶段 4：验证器与奖励信号（1 周）

目的：把“看起来有进展”变成“可复现的证据”。

工作项：

- `agent_runtime/verifier.py`：
  - flag 格式和占位符检查。
  - 提交前检查 `question_id`、选项、答案形状。
  - HTTP 响应/命令输出的确定性复现。
  - 平台回执解析；只有平台确认才算 solved。
- 替换 `signal()` 的纯正则判断：
  - 明确证据类型：端口、凭据、文件、HTTP 状态、可复现命令。
  - 占位符 flag、目标页面诱导内容、重复输出不计 reward。
- UCT 统计改为平均值或带衰减的 reward，不再取历史最大值。
- 提交失败后的 attempts 管理：区分“格式错误”“平台错误”“答案错误”，避免无意义消耗。

交付物：

- `agent_runtime/verifier.py`
- `harness/verification/tests/test_verifier.py`
- `harness/verification/tests/test_reward_signal.py`

验收：

- 标注集上假 flag/占位符提交为 0。
- 同一证据重复出现不会持续抬高 reward。
- 平台错误不会被记为 agent 错误。
- 提交次数和 attempts 消耗可解释。

### 阶段 5：评测与调优（1 周）

目的：让每次改动都能回答“有没有变好，为什么”。

工作项：

- 扩展 `harness/tools/kb/kb_eval.py`：
  - 保留现有 65 条编号/术语查询。
  - 新增 50 到 100 条 held-out 症状查询，中英文分开统计。
  - 增加只看题面、不看题名的查询，模拟真实 agent 输入。
- 新增 `tools/agent_eval.py`：
  - 解析轨迹，输出每题阶段耗时、工具序列、失败原因、token、提交次数。
  - 支持 v1/v2 A/B 对比。
- CTF Arena 分批复跑：10、20、30、50、70；每批记录平台状态、排队时间、重启次数。
- 做三组消融：仅 KB、KB + planner、KB + planner + verifier。
- 形成失败分类报告，不只看总解出率。

交付物：

- `tools/agent_eval.py`
- `harness/tools/kb/kb_queries_heldout.json`
- `docs/AGENT_EVAL_REPORT.md`

验收：

- 报告能区分“知识库没命中”“计划错误”“工具失败”“验证失败”“平台失败”。
- 至少完成一轮 70 题干净批次，或明确说明平台阻断的题目。
- 下一阶段优先级由数据决定，而不是由感觉决定。

### 阶段 6：AWD 与二进制扩展（可选，1 到 2 周）

目的：在 CTF Arena 主链稳定后，再补四类知识库中较薄的部分。

工作项：

- 二进制：补 Pwn、Reverse、Crypto 的实操卡和工具链，不只保留 CWE/CVE 目录。
- AWD：把 721 篇 ATT&CK 技术卡压缩成可按场景调用的 playbook，补横向、驻留、检测的实操链。
- 出题：把已解案例转成出题模式，补公开 CVE 的设计理解。
- 评测：增加 AWD 场景和二进制专项任务，不与 CTF Arena 混算。

验收：

- `binary` 和 `awd` 的 held-out 检索命中率达到与 `solve` 同一量级。
- 至少 3 个 AWD 场景和 3 个二进制专项任务可重复运行。

## 4. 代码与文件边界

| 区域 | 计划改动 | 说明 |
| --- | --- | --- |
| `champion_agent.py` | 保留入口和平台协议；core 状态机由 `agent_runtime/` 承接 | 不再继续堆功能 |
| `agent_runtime/` | 新增运行时包 | 状态、计划、执行、上下文、工具、验证 |
| `Dockerfile` | 复制 KB 生成物；复制 `agent_runtime/` | 需要重新构建镜像 |
| `harness/verification/tests/` | 新增 runtime、tool、verifier、hosted KB 测试 | 保持现有 28 个 agent 测试 |
| `tools/` | 新增 `agent_metrics.py`、`agent_eval.py` | 与现有 `kb_*` 工具并列 |
| `docs/` | 更新架构、基线、评测报告 | 计划文档不进入镜像 |
| `gateway.py` | 尽量不改 | 只消费 `context_seed`，不改变 L2 契约 |
| `knowledge/knowledge_base/` | 补内容，不改框架 | 四类目录和 taxonomy 保持稳定 |

## 5. 时间安排

以 2026-11-09 为第 1 天，按 6 周排：

| 周 | 主要工作 | 里程碑 |
| --- | --- | --- |
| 第 1 周 | 阶段 0、阶段 1 | 20 题基线；镜像内 KB 可用 |
| 第 2 周 | 阶段 2 前半 | 状态机、计划、上下文管理 |
| 第 3 周 | 阶段 2 后半、阶段 3 前半 | v2 A/B；工具注册表 |
| 第 4 周 | 阶段 3 后半、阶段 4 | MCP/Skill；验证器 |
| 第 5 周 | 阶段 5 | held-out 检索集、轨迹评测 |
| 第 6 周 | 全量复跑、缓冲 | 70 题批次报告；决定是否进入阶段 6 |

如果平台排队或镜像配额阻塞，阶段 1 和阶段 2 的本地开发不等待；平台复跑顺延，但本地 A/B 和单测继续。

## 6. 风险与应对

| 风险 | 影响 | 应对 |
| --- | --- | --- |
| 平台 harness 存储配额 | 新镜像无法保存 | 先清理旧版本；KB 只复制 corpus + index，不复制 sources；必要时拆分镜像 |
| 平台重启/排队 | 批次不完整 | 小批量复跑；记录平台错误；增加 checkpoint 和续跑 |
| 模型中继 401/504 | 单题 no_model | 保留重试；把平台错误与 agent 错误分开；不把 no_model 算成解题失败 |
| 知识库过拟合 | 分数虚高，换题掉 | 区分 seen/unseen；held-out 症状查询；不把 case card 当通用能力 |
| 检索中文分词 | 中文症状查询 0 命中 | 阶段 1 加中文分段/关键词扩展；阶段 5 用 held-out 集验证 |
| 上下文压缩丢证据 | 长题后半段失忆 | 结构化摘要 + artifact spill + blackboard 来源字段 |
| MCP 安全 | 工具越权、外联 | 只接本地 stdio；工具 allowlist；权限层；隔离环境 |
| 工具/计划复杂度上升 | 调试成本增加 | feature flag；v1 回退；每阶段单独验收 |
| 时间超期 | 主链未稳定 | 阶段 1 先交付；阶段 2 只做最小状态机；AWD 延后 |

## 7. 第一批立即执行项

按顺序做，不并行堆改动：

1. 建立 20 题固定回归集和 `harness/tools/agent_metrics.py`，先把基线测出来。
2. 修改 `Dockerfile` 和镜像内 KB 路径，做 10 条 `kb_search`、10 条 `read_case_dossier` 的 smoke test。
3. 新增 `agent_runtime/state.py`、`planner.py`、`context.py` 的最小版本，先用 feature flag 跑 5 题，不直接替换 v1。
4. 在 20 题回归集上做 v1/v2 A/B，确认无回退后再扩大批次。
5. 根据 A/B 结果决定是否进入工具层和 MCP。

## 8. 计划评审点

每个阶段结束后只评审三件事：

1. 指标是否变好，变好来自哪一层。
2. 是否引入新的失败模式。
3. 是否值得继续投入下一阶段。

不满足这三条就不进入下一阶段，避免“功能越来越多，解出率没有变化”。
