# Oi-CTF-Harness 智能体回归基线

> **历史版本说明：** 本文保留当时的回归/升级记录，旧 Runtime 路径仅用于 Git 历史定位。现行源码以根 README 和 oi_core、adapters 为准。

## 目的

这份基线不是“历史最好成绩”，而是后续每次改动的对照物。它固定题集、模型、镜像和统计口径，并把平台错误与 agent 错误分开。没有这份基线，core runtime、知识库和验证器的改动都无法判断是否真的有效。

## 固定回归集

回归集在 [`harness/tools/agent_regression_set.json`](../../tools/agent_regression_set.json)，共 20 题：

- 5 题 easy：000、035、052、053、054。
- 5 题 medium：003、021、030、048、050。
- 10 题 hard：001、005、008、010、015、033、034、040、043、049。

其中 052、053、054、035 作为已解锚点，用来发现回退；001、005、008、010、015、033、034、040、043、049 是上一轮未解目标；003 是题目选项元数据修复后的回归题；021、030、048、050 用于补 medium 覆盖。

CTF Arena 当前 115 题的元数据全部标为 `web`。因此这不是跨 Web/Pwn/Crypto 的横向集合；Pwn、Crypto、Reverse 需要另建专项集，避免把不同题型混成一个解出率。

## 采集协议

1. 固定镜像标签和模型。不要在同一次对比中换模型、换提示词或换题集。
2. 每题保存一个 run 目录，至少包含 `result.json`、`task.json` 和运行日志。
3. 平台重启、排队、`no_model`、401/504 单独标记，不计入 agent 解出率；同时保留 raw 数据，避免只报“好看的数字”。
4. 用固定命令汇总：

```bash
python harness/tools/agent_metrics.py \
  --runs-root /path/to/runs \
  --regression-set harness/tools/agent_regression_set.json \
  --json
```

5. 记录镜像是哪一个版本、模型 id、运行日期和平台状态。没有这些信息的结果不复用。

## 指标口径

| 指标 | 定义 |
| --- | --- |
| `solved` | `fully_solved=true`，且平台确认了全部问题 |
| `partial` | 至少一个 `solved`，但未覆盖全部问题 |
| `platform_error` | `no_model`、平台重启、range 未就绪等运行环境错误 |
| `llm_error` | 模型调用失败且不是平台侧错误 |
| `parse_error` | 连续 4 次以上无法解析工具调用 |
| `attempts_exhausted` | 提交次数耗尽，题目被锁 |
| `max_turns` | 达到轮次上限仍未完成 |
| `question_solve_rate` | 已确认问题数 / 题目问题总数 |
| `tool_calls_avg` | 单题平均工具调用数 |
| `model_calls_avg` | 单题平均模型调用数 |
| `elapsed_seconds_avg` | 单题平均墙钟时间 |

`result.json` 现在额外写入 `turns`、`model_calls`、`input_tokens`、`output_tokens`、`elapsed_seconds`，并写入 `runtime` 标签（core 为 `core`）。这些字段是运行指标，不改变答案和 `solved` 的语义。`harness/tools/agent_metrics.py` 会同时读取 `runtime_state.json` 和 `artifacts/`，汇总计划完成度、replan 次数和长输出落盘数量。

## 已知历史数据

上一轮 70 题批次记录为 36 solved、23 unsolved、11 cancelled、4 interrupted、6 superseded。该批次中途发生平台重启、排队和取消，不能作为干净基线，只能说明旧镜像的大致上限。当前 v4 镜像也没有本次生成的 `knowledge_local` 索引，因此本地 65/65 检索结果不能直接等同于托管运行结果。

当前本地知识库规模：

| 类别 | 文档数 |
| --- | --- |
| `solve` | 320 |
| `awd` | 822 |
| `binary` | 89 |
| `authoring` | 26 |
| 合计 | 1257 |

## 镜像接入验证

- `kb-smoke` 镜像内 `log_kb_status()` 读到 1257 docs / 2844 chunks。
- 10 条 `kb_search` 查询全部有结果；`read_case_dossier("CTFARENA-052")` 返回完整档案。
- 镜像 `registry.ctfy.io/<namespace>/lovensar-agent-v2:1.0.0-rc1-lovensar7` 已推送到 CTFY registry，digest `sha256:50a71352f17298bd156575cc15acb661a1435b7cf51f86874229eeea1e0ae44a`；它包含 `agent_runtime/`、`ctfswarm/skills/` 和 KB。镜像名中的 `v2` 是历史标签，当前代码默认 `CHAMPION_RUNTIME=core`；v2 运行模式已裁撤。
- 新 harness `<namespace>/lovensar-agent-v2` 指向该镜像；原 `lovensar-agent` 已恢复到 v4。
- 镜像内 smoke 通过：`RuntimeState`、技能选择、MCP 调用、KB 索引都可用；dry-run 退出码 0。
- 平台 conformance 和 dry-run probe 均为 `passed`，`probe_hardened=true`。
- `POST /eval/harnesses/{id}/versions` 仍返回 `409 harness_not_admitted`，因为 `review_status=pending`；需要平台审核后才能保存版本和开评测。
- 镜像是在 `lovensar5` 基底上叠加新 runtime/KB 的等价镜像。完整 Dockerfile 干净构建仍受构建机 pip 下载阻塞，未完成。

## 本地端到端

用一个本地伪造题 `LOCAL-001` 验证真实模型和工具循环：附件里放 `FLAG{local_agent_works_2026}`，模型读取附件并提交。下表为历史批次的 v1/v2 对照记录；v2 模式现已裁撤，仅作历史基线留存：

| runtime | 结果 | 工具调用 | 模型调用 | input / output tokens | 耗时 |
| --- | --- | --- | --- | --- | --- |
| v1 | `fully_solved=true` | 2 | 3 | 14095 / 331 | 18.4s |
| v2 | `fully_solved=true` | 2 | 4 | 18884 / 268 | 7.0s |

core 使用 `CHAMPION_RUNTIME=core`（默认），写出 `runtime_state.json`，并在消息变长时做确定性上下文压缩。每轮工具调用后都会 checkpoint；同题重启时，未完成的 state 会被恢复，已完成的 state 不会重放。`agent_runtime/verifier.py` 在提交前检查 question_id、选项和占位符 flag；占位符不再被 `signal()` 当作进展。`agent_runtime/tools.py` 为工具声明必填字段、只读/并行/网络属性，core 在分发前统一校验参数。core 支持模型用 JSON 数组一次提交最多 3 个**只读**工具调用，按顺序执行并合并结果；包含 bash、browser、submit 等有状态调用时会整组拒绝。初始计划段（`initial_plan`/`format_plan`）作为可选提示段落入 core，由任务字段 `initial_plan` 或环境变量 `CHAMPION_INITIAL_PLAN` 显式开启，默认关闭；原 v2 的技能卡选择注入（`select_skills`/`format_skills`）已放弃，技能召回由 KB 检索与 planner 承接，模块本身保留可复用。`agent_runtime/mcp.py` 提供了只走本地 stdio 的最小 MCP 客户端（initialize、tools/list、tools/call），但还没有把 MCP 工具接入 solver 的 dispatch。core 对超过 5000 字符的工具结果会把完整内容写入 `artifacts/`，消息里只保留预览和路径。

这次运行暴露并修复了三个本地问题：提示词硬编码 `/ctfy/work`、模型省略 `tool` 字段时无法解析、模型空 content 不重试。OpenCode 端点还需要 `x-opencode-session` 请求头和浏览器 UA，否则会 403。

## 本地压力测试

用 4 个本地伪造任务做历史 v1/v2 交叉验证：文件读取、base64 解码、隐藏文件、localhost HTTP（v2 现已裁撤，下表为历史记录）。

| runtime | 结果 |
| --- | --- |
| v1 | 前 3 个解出，localhost HTTP 在 6 轮内未完成 |
| v2 | 给 10 轮时文件、base64 解出；localhost HTTP 未完成 |

v2 在简单文件题上比 v1 多消耗模型调用。原因是 v2 的计划、技能卡和 replan 会增加上下文和轮次。后来把“成功执行的 bash/browser”也算作进度，避免在已经成功的侦察后过早 replan；修完后 v2 文件题稳定解出。

## 70 题 campaign 的封装故障

campaign `<campaign-id>` 的 18 个 run 被平台标记为 `no_model`，平台又自动重试并 supersede 了 9 个旧 run。artifact 的 `stdout.log` 是：

```text
[!] LLM error: request_json() got an unexpected keyword argument 'headers'
```

原因不是 `max_turns`，也不是平台重启，而是镜像里沿用旧 `http_support.py`，缺少 `request_json(headers=...)`。旧 campaign 已取消。

本地已重新构建带修复的镜像，digest `sha256:c6f208e271a69ea7cf59415fbfe263ae9e1815fbc3425ba431430489a3b25b4a`，并用它手动解出 CTFARENA-000。该镜像还需要用 registry 写权限重新推送，才能更新 harness 并重启 70 题 campaign。

## 本地直连平台

不经过平台 eval 容器，直接用 MCP 启动实例、把实例信息写成 `task.json`、在本地/测试主机运行 agent、再通过平台 API 提交和停止实例，是可行的。

- `CTFARENA-000` 在 `<eval-host>` 上用 `lovensar-agent-v2` 镜像手动跑通：2 次工具调用、3 次模型调用、7.9 秒，平台确认 `fully_solved=true`。
- `CTFARENA-005` 是 public HTTPS 目标，不需要 WireGuard。Windows 本地历史 v2 批次运行在 40 轮内未解出，主要受 Windows shell 命令差异影响。
- 同一个 005 在 Linux 镜像里完整跑了 50 次模型调用、27 次工具调用、约 13.3 分钟，最终 `max_turns` 未解出；实例已停止。
- 这说明“绕开平台 eval 容器、手动一题一题跑”的链路可用：MCP 起实例、写 task.json、运行镜像、平台回执、停止实例。

## 在线 MCP

`agent_runtime/mcp_http.py` 已连接平台 `https://ctfy.tsinghua.edu.cn/api/v1/mcp/`：

- `initialize` 返回 `ctfy 3.4.6`。
- `tools/list` 返回 96 个工具。
- `agent.mcp_call("get_me")`、`"list_competitions"`、`"list_competition_challenges"` 和 `"get_challenge"` 正常返回。
- 一个本地 QA 任务让 agent 调用 `mcp get_me`，再按正确 question_id 提交 `display_name`，结果为 `fully_solved=true`，2 次工具调用、3 次模型调用、14.5 秒。
- `start_instance`、`get_instance`、`stop_instance` 在 CTFARENA-000 上跑通，实例已停止。

尝试让本地 agent 直接解 CTFARENA-000 时，平台返回上游限流 `Rate limited by upstream API, please retry later`，因此这次没有完成真实目标解题。上述测试没有打印 token。

## 待填基线

在干净批次完成前，以下字段保持“待测”，不写猜测值：

| 字段 | 值 |
| --- | --- |
| 镜像标签 | 待测 |
| 模型 id | 待测 |
| 运行日期 | 待测 |
| 运行题数 | 20 |
| solved | 待测 |
| partial | 待测 |
| platform_error | 待测 |
| question_solve_rate | 待测 |
| tool_calls_avg | 待测 |
| model_calls_avg | 待测 |
| elapsed_seconds_avg | 待测 |

## 下一步

先完成阶段 1，把 `knowledge_local` 的 corpus 和索引装进镜像；再用这 20 题跑一次干净的 v4/v5 对照。基线完成后，本文件改为记录实际数值，并作为 core runtime 的对照表。
